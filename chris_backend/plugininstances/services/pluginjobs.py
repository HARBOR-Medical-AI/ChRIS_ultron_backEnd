"""
Plugin job manager module that provides the interface for submitting and
checking the execution status of plugin jobs running in a remote compute 
environment (ChRIS / pfcon interface) as well as deleting them when finished.
"""

import logging
import os
import re
import io
import secrets
import time
import zipfile
from typing import List, Optional

from celery.exceptions import SoftTimeLimitExceeded

from pfconclient.client import JobType
from pfconclient.exceptions import (PfconRequestException,
                                    PfconRequestInvalidTokenException)

from django.utils import timezone
from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework.authtoken.models import Token

from core.utils import json_zip2str
from core.models import (ChrisFolder, ChrisLinkFile, PathAccessError,
                         validate_path_access)
from core.registration import FileRegistrar, FolderIndex, Stopped, parent_path
from core.storage import IrregularFile, in_tree, is_plain_path, sanitized_path
from plugininstances.models import PluginInstance, PluginInstanceLock
from userfiles.models import UserFile
from .abstractjobs import ARM_REMOTE_CLEANUP, PluginInstanceJob


logger = logging.getLogger(__name__)


class PluginInstanceAppJob(PluginInstanceJob):
    """
    ``PluginInstanceAppJob`` provides a concrete implementation for managing a remote 
    app job related to a plugin instance.
    """

    status = 'scheduled'

    def __init__(self, plugin_instance):
        super().__init__(plugin_instance)
        self.l_plugin_inst_param_instances = self.c_plugin_inst.get_parameter_instances()
        # the token of the registration this object runs, whether it resumes an earlier
        # run's, the output files it expects (their paths in the output folder, sanitized),
        # the link files it wrote and how many output files it registered
        self._registration_token = None
        self._resume = False
        self._expected = set()
        self._links_written = set()
        self._files_registered = 0

    def run(self):
        """
        Run the plugin instance app job via a call to a remote pfcon service.
        """
        if not self.is_runnable():
            return

        job_id = self.str_job_id
        plugin = self.c_plugin_inst.plugin
        plugin_type = plugin.meta.type
        inputdirs = []

        d_unextpath_params, d_path_params = self.get_plugin_instance_path_parameters()
        for path_param_value in [param_value for param_value in d_path_params.values()]:
            # the value of each parameter of type 'path' is a string
            # representing a comma-separated list of paths in obj storage
            inputdirs = inputdirs + path_param_value.split(',')

        try:
            if plugin_type == 'ds':
                # checked by the copy job when there was one
                inputdirs.append(self.previous_output_path(
                    check=not self.pfcon_client.requires_copy_job))
            elif not inputdirs and not self.pfcon_client.requires_copy_job:
                inputdirs.append(self.manage_empty_inputdir())
        except Exception as e:
            logger.error(f'[CODE01,{job_id}]: Error creating plugin job, detail: {str(e)}')
            self.end('cancelled', 'scheduled', 'CODE01')  # giving up
            return

        # create job description dictionary
        job_descriptors = {
            'entrypoint': self._assemble_exec(plugin.selfpath, plugin.selfexec, plugin.execshell),
            'args': self.get_cmd_args(),
            'args_path_flags': [*d_unextpath_params.keys(), *d_path_params.keys()],
            'auid': self.c_plugin_inst.owner.username,
            'number_of_workers': self.c_plugin_inst.number_of_workers,
            'cpu_limit': self.c_plugin_inst.cpu_limit,
            'memory_limit': self.c_plugin_inst.memory_limit,
            'gpu_limit': self.c_plugin_inst.gpu_limit,
            'image': plugin.dock_image,
            'type': plugin_type,
            'env': self._compute_env_vars()
        }

        job_zip_file_content = None
        job_timeout = 200

        if self.pfcon_client.pfcon_innetwork:
            output_dir = self.c_plugin_inst.get_output_path()

            job_descriptors['input_dirs'] = inputdirs
            job_descriptors['output_dir'] = output_dir

            if self.storage_env in ('filesystem', 'fslink'):
                # remote pfcon requires both the input and output dirs to exist
                os.makedirs(os.path.join(settings.MEDIA_ROOT, output_dir), exist_ok=True)
        else:
            # create zip file to transmit
            try:
                job_zip_file = self.create_zip_file(inputdirs)
            except Exception:
                self.end('cancelled', 'scheduled', 'CODE01')  # giving up
                return
            job_zip_file_content = job_zip_file.getvalue()
            job_timeout = 9000

        pfcon_url = self.pfcon_client.url
        logger.info(f'Submitting plugin job {job_id} to pfcon url -->{pfcon_url}<--')
        try:
            d_resp = self._submit(JobType.PLUGIN, job_id, job_descriptors, 
                                  job_zip_file_content, job_timeout)
        except PfconRequestException as e:
            d_resp = self.submitted_elsewhere(JobType.PLUGIN, 'plugin', e)

            if d_resp is None:
                self.end('cancelled', 'scheduled', 'CODE01')  # giving up
                return
        else:
            logger.info(f'Successfully submitted plugin job {job_id} to pfcon url '
                        f'-->{pfcon_url}<--')

        # update the job status and summary
        # https://github.com/HARBOR-Medical-AI/ChRIS_ultron_backEnd/issues/408
        now = timezone.now()
        fields = {'raw': json_zip2str(d_resp), 'start_date': now, 'end_date': now}

        if not self.pfcon_client.requires_copy_job:
            # initial status
            fields['summary'] = self.get_job_status_summary(d_resp=d_resp,
                                                            push_path_status=True)
        self.submitted('started', **fields)

    @staticmethod
    def _assemble_exec(selfpath: Optional[str], selfexec: str, execshell: Optional[str]) -> List[str]:
        entrypoint_path = selfexec
        if selfpath:
            entrypoint_path = os.path.join(selfpath, selfexec)
        if not execshell:
            return [entrypoint_path]
        return [execshell, entrypoint_path]

    def _compute_env_vars(self):
        """
        Helper method to compute a list of environment variables to be injected into
        the remote plugin instance app's container.
        """
        job_id = self.str_job_id
        plugin_inst = self.c_plugin_inst
        plugin = plugin_inst.plugin
        plugin_type = plugin.meta.type
        username = plugin_inst.owner.username
        email = plugin_inst.owner.email

        token, _ = Token.objects.get_or_create(user=plugin_inst.owner)

        env = [f'CHRIS_JID={job_id}', f'CHRIS_PLG_INST_ID={plugin_inst.id}',
               f'CHRIS_USER_USERNAME={username}', f'CHRIS_USER_EMAIL={email}',
               f'CHRIS_USER_TOKEN={token.key}']

        if plugin_type != 'fs':
            prev_id = plugin_inst.previous.id
            env.append(f'CHRIS_PREV_PLG_INST_ID={prev_id}')
            env.append(f'CHRIS_PREV_JID={self.str_job_id_prefix + str(prev_id)}')

        if plugin_inst.workflow:
            workflow_instances_info = ''
            for inst in plugin_inst.workflow.plugin_instances.all():
                workflow_instances_info += f'{inst.title}:{inst.id},'
            env.append(f'CHRIS_WORKFLOW_ID={plugin_inst.workflow.id}')
            env.append(f'CHRIS_PIPELINE_ID={plugin_inst.workflow.pipeline.id}')
            env.append(f'CHRIS_WORKFLOW_PLG_INSTANCES={workflow_instances_info[:-1]}')
        return env

    def check_exec_status(self):
        """
        Check a plugin instance app job's execution status. If the job has timed out then
        the job is cancelled. Otherwise the job's execution status is fetched from the
        remote and, once the job has ended (with or without errors), the instance moves
        on: an upload job, or a task of its own that registers the output files.
        """
        if self.c_plugin_inst.status == 'started':
            job_id = self.str_job_id

            if self._job_has_timeout():
                logger.error(f'[CODE13,{job_id}]: Error, plugin job exceeded maximum '
                             f'execution time')
                return self.cancel_exec('CODE13', 'started').status

            pfcon_url = self.pfcon_client.url
            logger.info(f'Sending job status request to pfcon url -->{pfcon_url}<-- for '
                        f'plugin job {job_id}')
            try:
                d_resp = self._get_status(JobType.PLUGIN, job_id)
            except PfconRequestException as e:
                logger.error(f'[CODE02,{job_id}]: Error getting plugin job status at '
                             f'pfcon url -->{pfcon_url}<--, detail: {str(e)}')
                return self.c_plugin_inst.status  # return, periodic task will retry later

            status = d_resp['compute']['status']
            logger.info('Current plugin job %s remote status = %s %s', job_id, status,
                        d_resp['compute'].get('message') or '')
            logger.info(f'Current plugin job {job_id} plugin instance DB status = '
                        f'{self.c_plugin_inst.status}')

            # only while started: another task may have moved it on meanwhile
            written = self.c_plugin_inst.update_if_status(
                'started', summary=self.get_job_status_summary(d_resp),
                raw=json_zip2str(d_resp))
            if not written:
                return written.status

            if status == 'finishedSuccessfully':
                self.handle_finished_successfully_status()
            elif status == 'finishedWithError':
                self.handle_finished_with_error_status()
            elif status == 'undefined':
                self.handle_undefined_status()
        return self.c_plugin_inst.status
    
    def delete(self):
        """
        Delete a plugin instance app job from the remote compute. It connects to the
        remote service to delete the job.
        """
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(f'Deleting job {job_id} from pfcon at url '
                    f'-->{pfcon_url}<--')
        try:
            self._delete(JobType.PLUGIN, job_id)
        except PfconRequestException as e:
            logger.error(f'[CODE12,{job_id}]: Error deleting job from '
                             f'pfcon at url -->{pfcon_url}<--, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE12'
        else:
            logger.info(f'Successfully deleted job {job_id} from pfcon at '
                        f'url -->{pfcon_url}<--')
            if self.c_plugin_inst.error_code == 'CODE12':
                self.c_plugin_inst.error_code = ''
        
    def get_cmd_args(self) -> List[str]:
        app_args = []

        # append the parameters to app's argument list
        for param_inst in self.l_plugin_inst_param_instances:
            param = param_inst.plugin_param
            value = param_inst.value

            if param.action == 'store':
                app_args.append(param.flag)
                app_args.append(str(value))  # convert all argument values to string
            elif param.action == 'store_true' and value:
                app_args.append(param.flag)
            elif param.action == 'store_false' and not value:
                app_args.append(param.flag)
        return app_args

    def get_plugin_instance_path_parameters(self):
        """
        Get the unextpath and path parameters dictionaries in a tuple. The keys and
        values in these dictionaries are parameters' flag and value respectively.
        """
        path_parameters_dict = {}
        unextpath_parameters_dict = {}

        for param_inst in self.l_plugin_inst_param_instances:
            param = param_inst.plugin_param
            value = param_inst.value

            if param.type == 'unextpath':
                unextpath_parameters_dict[param.flag] = value

            if param.type == 'path':
                path_parameters_dict[param.flag] = value
        return unextpath_parameters_dict, path_parameters_dict

    def get_ts_plugin_instance_parameters(self):
        """
        Get the 'ts' plugin's special parameters in a tuple: the ids of its input plugin
        instances, the regular expressions that filter their objects and the
        'groupByInstance' flag (no ids, no expressions and False for another plugin).
        """
        plg_inst_ids = regexs = []
        group_by_instance = False

        if self.c_plugin_inst.plugin.meta.type == 'ts':
            for param_inst in self.l_plugin_inst_param_instances:
                if param_inst.plugin_param.name == 'plugininstances':
                    # string param that represents a comma-separated list of ids
                    plg_inst_ids = param_inst.value.split(',') if param_inst.value else []
                elif param_inst.plugin_param.name == 'filter':
                    # string param that represents a comma-separated list of regular expr
                    regexs = param_inst.value.split(',') if param_inst.value else []
                elif param_inst.plugin_param.name == 'groupByInstance':
                    group_by_instance = param_inst.value
        return plg_inst_ids, regexs, group_by_instance

    def get_ts_plugin_instance_input_objs(self):
        """
        Get a tuple whose first element is a dictionary with keys that are the ids of
        each input plugin instance to this 'ts' plugin instance. The values of
        this dictionary are also dictionaries containing the output dir of the plugin
        instances and the list of all the objects under the output dir that match a
        regular expression. The second element of the tuple indicates the value of the
        'groupByInstance' flag for this 'ts' plugin instance.
        """
        job_id = self.str_job_id
        plg_inst_ids, regexs, group_by_instance = self.get_ts_plugin_instance_parameters()

        d_objs = {}
        for i, inst_id in enumerate(plg_inst_ids):
            try:
                plg_inst = PluginInstance.objects.get(pk=int(inst_id))
            except PluginInstance.DoesNotExist:
                logger.error(f"[CODE05,{job_id}]: Couldn't find any plugin instance with "
                             f"id {inst_id} while processing input instances to 'ts' "
                             f"plugin instance with id {self.c_plugin_inst.id}")
                self.c_plugin_inst.error_code = 'CODE05'
                raise

            output_path = plg_inst.get_output_path()
            all_obj_paths = set()
            visited_paths = set()
            self.find_all_storage_object_paths(output_path, all_obj_paths, visited_paths)

            if (i < len(regexs)) and regexs[i]:
                r = re.compile(regexs[i])
                d_objs[plg_inst.id] = {'output_path': output_path,
                                       'objs': [obj for obj in all_obj_paths if
                                                r.search(obj)]}
            else:
                d_objs[plg_inst.id] = {'output_path': output_path,
                                       'objs': list(all_obj_paths)}
        return d_objs, group_by_instance

    def manage_empty_inputdir(self):
        """
        This method is responsible for managing the 'inputdir' in the case of
        FS and TS plugins. FS and TS plugins do not have an inputdir spec, since this
        is only a requirement for DS plugins. Nonetheless, the remote services do
        require some non-zero inputdir spec in order to operate correctly.

        The hack here is to store data somewhere in storage and accessing it as a
        "pseudo" inputdir for FS and TS plugins. We create a "dummy" inputdir with a
        small dummy text file in storage. This is then transmitted as an 'inputdir'
        to the compute environment and can be completely ignored by the plugin.
        """
        job_id = self.str_job_id
        data_dir = os.path.join(os.path.expanduser("~"), 'data')

        str_inputdir = os.path.join(data_dir, 'squashEmptyDir').lstrip('/')
        str_squashFile = os.path.join(str_inputdir, 'squashEmptyDir.txt')
        str_squashMsg = 'Empty input dir.'

        try:
            if not self.storage_manager.obj_exists(str_squashFile):
                with io.StringIO(str_squashMsg) as f:
                    self.storage_manager.upload_obj(str_squashFile, f.read(),
                                                    content_type='text/plain')
        except Exception as e:
            logger.error(f'[CODE07,{job_id}]: Error while uploading file '
                         f'{str_squashFile} to storage, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE07'
            raise
        return str_inputdir

    def _check_path_access(self, linked_path):
        """
        Raise a ``ValueError`` (and set the CODE17 error code) if the plugin
        instance owner is not allowed to access the given path. Authorization is
        delegated to ``core.models.validate_path_access`` so the exact
        same rule enforced at job submission time is re-enforced at runtime when
        ChRIS link files are followed or created (link files can point anywhere,
        so they must be re-checked).
        """
        try:
            validate_path_access(self.c_plugin_inst.owner, linked_path)
        except PathAccessError:
            job_id = self.str_job_id
            logger.error(
                f'[CODE17,{job_id}]: Found unauthorized input path {linked_path} '
                f'that the plugin instance owner is not allowed to access')
            self.c_plugin_inst.error_code = 'CODE17'
            raise ValueError(f'Invalid input path: {linked_path}')

    def find_all_storage_object_paths(self, storage_path, obj_paths, visited_paths):
        """
        Find all object storage paths from the passed storage path (a file or a folder)
        by recursively following ChRIS links. The resulting set of object paths is given
        by the obj_paths set argument. A path in the tree of one listed already is not
        listed again, which ends a loop of links.
        """
        if not any(in_tree(storage_path, visited) for visited in visited_paths):
            visited_paths.add(storage_path.rstrip('/'))
            job_id = self.str_job_id
            output_dir = self.c_plugin_inst.get_output_path()

            try:
                l_ls = self.storage_manager.ls(storage_path)
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                logger.error(f'[CODE06,{job_id}]: Error while listing storage files '
                             f'in {storage_path}, detail: {str(e)}')
                self.c_plugin_inst.error_code = 'CODE06'
                raise

            for obj_path in l_ls:
                if obj_path.endswith('.chrislink'):
                    try:
                        linked_path = self.storage_manager.download_obj(
                            obj_path).decode().strip()
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as e:
                        logger.error(f'[CODE08,{job_id}]: Error while downloading file '
                                     f'{obj_path} from storage, detail: {str(e)}')
                        self.c_plugin_inst.error_code = 'CODE08'
                        raise

                    if f'{output_dir}/'.startswith(linked_path.rstrip('/') + '/'):
                        # link files are not allowed to point to the output dir or any
                        # of its ancestors
                        logger.error(
                            f'[CODE17,{job_id}]: Found invalid input path {linked_path} '
                            f'pointing to an ancestor of the output dir: '
                            f'{output_dir}')
                        self.c_plugin_inst.error_code = 'CODE17'
                        raise ValueError(f'Invalid input path: {linked_path}')

                    # link files can point anywhere, so re-enforce the access rule
                    # to prevent following links into unauthorized data
                    self._check_path_access(linked_path)

                    self.find_all_storage_object_paths(linked_path, obj_paths,
                                                       visited_paths)  # recursive call
                obj_paths.add(obj_path)

    def create_zip_file(self, storage_paths):
        """
        Create job zip file ready for transmission to the remote from a list of storage
        paths (prefixes).
        """
        job_id = self.str_job_id
        memory_zip_file = io.BytesIO()
        all_obj_paths = set()

        with zipfile.ZipFile(memory_zip_file, 'w', zipfile.ZIP_DEFLATED) as job_data_zip:
            for storage_path in storage_paths:
                obj_paths = set()
                visited_paths = set()

                self.find_all_storage_object_paths(storage_path, obj_paths,
                                                   visited_paths)
                for obj_path in obj_paths:
                    if obj_path not in all_obj_paths:  # add a file to the zip only once
                        try:
                            contents = self.storage_manager.download_obj(obj_path)
                        except Exception as e:
                            logger.error(f'[CODE08,{job_id}]: Error while downloading file '
                                         f'{obj_path} from storage, detail: {str(e)}')
                            self.c_plugin_inst.error_code = 'CODE08'
                            raise
                        
                        zip_path = obj_path.replace(storage_path, '', 1).lstrip('/')
                        job_data_zip.writestr(zip_path, contents)
                        all_obj_paths.add(obj_path)

        memory_zip_file.seek(0)
        return memory_zip_file

    def unpack_zip_file(self, zip_file_content):
        """
        Unpack job zip file from the remote into storage.
        """
        job_id = self.str_job_id
        try:
            memory_zip_file = io.BytesIO(zip_file_content)
            with zipfile.ZipFile(memory_zip_file, 'r', zipfile.ZIP_DEFLATED) as job_zip:
                filenames = job_zip.namelist()
                logger.info(f'{len(filenames)} files to decompress for job {job_id}')
                output_path = self.c_plugin_inst.get_output_path() + '/'

                for fname in filenames:
                    content = job_zip.read(fname)
                    storage_fname = output_path + fname.lstrip('/')
                    try:
                        self.storage_manager.upload_obj(storage_fname, content)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as e:
                        logger.error(f'[CODE07,{job_id}]: Error while uploading file '
                                     f'{storage_fname} to storage, detail: {str(e)}')
                        self.c_plugin_inst.error_code = 'CODE07'
                        raise ValueError(str(e))
                    self._expect(fname.lstrip('/'))
        except (ValueError, SoftTimeLimitExceeded):
            raise
        except Exception as e:
            logger.error(f'[CODE04,{job_id}]: Received bad zip file from remote, '
                         f'detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE04'
            raise

    def expect_json_files(self, json_file_content):
        """
        Have the registration register the files that the job JSON file from the remote
        lists in the output folder (it finds them in storage), once the JSON is checked to
        be about this instance's output folder (CODE16).
        """
        job_id = self.str_job_id
        plg_inst_output_path = self.c_plugin_inst.get_output_path()
        job_output_path = json_file_content['job_output_path']

        if job_output_path != plg_inst_output_path:
            err_msg = f'Received {job_output_path} != {plg_inst_output_path} output path'
            logger.error(f'[CODE16,{job_id}]: Inconsistency between received '
                         f'JSON file and storage, detail: {err_msg}')
            self.c_plugin_inst.error_code = 'CODE16'
            raise ValueError(err_msg)

        for path in json_file_content['rel_file_paths']:
            self._expect(path)

    def _expect(self, path):
        """
        Have the registration register the file at ``path`` in the output folder, under
        the path ``sanitize_obj_names`` gives it. Not a file whose name has nothing but
        commas and white space (that renaming deletes it), nor a link file (a plugin may
        not write one: the registration deletes it), nor a path with a '.' or '..' name
        in it (``is_plain_path``), which no row may have: the rows are inserted in bulk,
        without the check of ``ChrisFile.save``.
        """
        path = sanitized_path(path)
        if path and is_plain_path(path) and not path.endswith('.chrislink'):
            self._expected.add(path)

    def _handle_unextpath_parameters(self, unextpath_parameters_dict):
        """
        Internal method to handle parameters of type 'unextpath' passed to the
        plugin instance app job.
        """
        output_dir: str = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner

        (link_parent_folder, _) = ChrisFolder.objects.get_or_create(
            path=output_dir, owner=owner)

        for param_flag in unextpath_parameters_dict:
            # each parameter value is a string of one or more paths separated by comma
            path_list = unextpath_parameters_dict[param_flag].split(',')

            for path in path_list:
                self._create_chris_link_file(path, link_parent_folder)

    def _create_chris_link_file(self, linked_path, parent_folder):
        """
        Internal method to create output ChRIS link files generated for the plugin
        instance.

        NOTE:
        Full storage path names are given to the link file names, allowing
        for each copy argument to have its own link file in the output directory.

        NB: This preservation could exhaust DB string lengths!
        """
        job_id: str = self.str_job_id
        output_dir: str = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner
        path = linked_path.rstrip('/')

        if f'{output_dir}/'.startswith(path + '/'):
            # paths are not allowed to point to the output dir or any
            # of its ancestors
            logger.error(f'[CODE17,{job_id}]: Found invalid input path {linked_path} '
                         f'pointing to an ancestor of the output dir: '
                         f'{output_dir}')
            self.c_plugin_inst.error_code = 'CODE17'
            raise ValueError(f'Invalid input path: {linked_path}')

        # re-enforce the access rule: only paths the plugin instance owner is
        # authorized to access may be turned into output link files
        self._check_path_access(path)

        # another link to the same path in the same folder (from two parents' outputs) is
        # this one: written and counted once
        if (path, parent_folder.path) in self._links_written:
            return
        self._links_written.add((path, parent_folder.path))

        name = path.replace('/', '_')
        try:
            # a folder, or a file: a path that is neither gets no link file
            if (ChrisFolder.objects.filter(path=path).exists()
                    or self.storage_manager.obj_exists(path)):
                link_file = self._save_link_file(
                    self._link_file(path, owner, parent_folder, name), name)
                logger.debug(f'Creating link file -->'
                             f'{link_file.fname.name}<-- for job {job_id}')
                # what it holds is the path it links
                self.c_plugin_inst.size += len(link_file.path.encode())
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(f'[CODE09,{job_id}]: Error while creating link file '
                         f'to {path} from {parent_folder.path} in storage, '
                         f'detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE09'
            raise

    @staticmethod
    def _link_file(path, owner, parent_folder, name):
        """
        The link file named ``name`` in ``parent_folder`` to ``path``: the one an earlier
        run of the registration created, whose storage object saving it writes again
        (pfcon's fslink storage removes every link file from an output folder it lists),
        or a new one. Raises when that name links another path: two paths whose names
        come out the same.
        """
        fname = os.path.join(parent_folder.path, f'{name}.chrislink')
        link_file = ChrisLinkFile.objects.filter(fname=fname).first()

        if link_file is None:
            return ChrisLinkFile(path=path, owner=owner, parent_folder=parent_folder)

        if link_file.path != path:
            raise ValueError(f'{fname} links {link_file.path}, not {path}')
        return link_file

    @staticmethod
    def _save_link_file(link_file, name):
        """
        Save ``link_file``, named ``name``, which writes its storage object, and return
        it; or the row another run of the registration inserted since ``_link_file``
        looked, when that row links the same path (raises when it links another).
        """
        try:
            with transaction.atomic():
                link_file.save(name=name)
        except IntegrityError:
            other = ChrisLinkFile.objects.get(fname=link_file.fname.name)
            if other.path != link_file.path:
                raise ValueError(f'{other.fname.name} links {other.path}, '
                                 f'not {link_file.path}') from None
            return other
        return link_file

    def _handle_unextpath_parameters_innetwork_filesystem(self, unextpath_parameters_dict):
        """
        Internal method to handle parameters of type 'unextpath' passed to the
        plugin instance app job.

        NOTE:
        Full storage path names are now preserved in the copy process, allowing
        for each copy argument to be preserved in its own directory tree in the
        destination.

        NB: This preservation could exhaust DB string lengths!
        """
        job_id: str = self.str_job_id
        outputdir: str = self.c_plugin_inst.get_output_path()

        for param_flag in unextpath_parameters_dict:
            # each parameter value is a string of one or more paths separated by comma
            path_list = unextpath_parameters_dict[param_flag].split(',')

            for path in path_list:
                try:
                    obj_list = self.storage_manager.ls(path)
                except SoftTimeLimitExceeded:
                    raise
                except Exception as e:
                    logger.error(f'[CODE06,{job_id}]: Error while listing storage files '
                                 f'in {path}, detail: {str(e)}')
                    self.c_plugin_inst.error_code = 'CODE06'
                    raise

                if len(obj_list) == 1 and obj_list[0] == path:  # path was a file
                    path = os.path.dirname(path)
                    str_source_trace_dir = path.replace('/', '_')
                else:
                    str_source_trace_dir = path.rstrip('/').replace('/', '_')

                obj_output_path_prefix = outputdir + '/' + str_source_trace_dir

                for obj in obj_list:
                    # Uncomment the following to fire up a trace event, accessible via
                    #                   telnet localhot 6900
                    # Note, you might need to change the term_size on an ad-hoc manner
                    # set_trace(host = "0.0.0.0", port = 6900, term_size = (223, 60))
                    obj_output_path = obj_output_path_prefix + '/' + obj.replace(
                        path, '', 1).lstrip('/')
                    self._copy_to_output(obj, obj_output_path)

    def _handle_ts_unextracted_input_objs(self, d_ts_input_objs, group_by_instance):
        """
        Internal method to handle a 'ts' plugin's input instances' filtered objects
        (which are not extracted from object storage).
        """
        job_id = self.str_job_id
        outputdir = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner
        link_folders = {}

        for plg_inst_id in d_ts_input_objs:
            plg_inst_output_path = d_ts_input_objs[plg_inst_id]['output_path']
            obj_list = d_ts_input_objs[plg_inst_id]['objs']
            plg_inst_outputdir = outputdir

            if group_by_instance:
                plg_inst_outputdir = os.path.join(outputdir, str(plg_inst_id))

            for obj in obj_list:
                obj_output_path = os.path.join(plg_inst_outputdir, obj.replace(
                    plg_inst_output_path, '', 1).lstrip('/'))

                if obj.endswith('.chrislink'):
                    try:
                        path = self.storage_manager.download_obj(obj).decode().strip()
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as e:
                        logger.error(f'[CODE08,{job_id}]: Error while downloading file '
                                     f'{obj} from storage, detail: {str(e)}')
                        self.c_plugin_inst.error_code = 'CODE08'
                        raise

                    folder_path = os.path.dirname(obj_output_path)
                    parent_folder = link_folders.get(folder_path)

                    if parent_folder is None:
                        (parent_folder, _) = ChrisFolder.objects.get_or_create(
                            path=folder_path,
                            owner=owner)
                        link_folders[folder_path] = parent_folder

                    # also the one an earlier run created: the remote removed its file
                    self._create_chris_link_file(path, parent_folder)
                else:
                    self._copy_to_output(obj, obj_output_path)

    def _copy_to_output(self, obj, obj_output_path):
        """
        Copy the object at ``obj`` in storage to ``obj_output_path`` in the output folder,
        which the registration then expects, unless an earlier run of the registration
        copied it there (and renamed it, if its name has commas). A copy that fails is
        logged and raised, with CODE09.
        """
        job_id = self.str_job_id
        outputdir = self.c_plugin_inst.get_output_path()
        path = obj_output_path[len(outputdir) + 1:]
        renamed = f'{outputdir}/{sanitized_path(path)}'
        try:
            if not (self.storage_manager.obj_exists(obj_output_path)
                    or (renamed != obj_output_path
                        and self.storage_manager.obj_exists(renamed))):
                self.storage_manager.copy_obj(obj, obj_output_path)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(f'[CODE09,{job_id}]: Error while copying file '
                         f'from {obj} to {obj_output_path} in storage, '
                         f'detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE09'
            raise
        self._expect(path)

    def handle_finished_successfully_status(self):
        """
        Handle the 'finishedSuccessfully' status returned by the remote compute.
        """
        self._job_ended()

    def handle_finished_with_error_status(self):
        """
        Handle the 'finishedWithError' status returned by the remote compute.
        """
        self._job_ended()

    def _job_ended(self):
        """
        The remote job has ended, whichever way: the task that moves the instance on, out of
        'started', has its output uploaded (an upload job, on the queue of submissions) or
        registered (the registration asks the remote how the job ended).
        """
        now = timezone.now()

        if self.pfcon_client.requires_upload_job:
            # the upload job fetches the files into CUBE storage, and its status check
            # then registers them
            if self.c_plugin_inst.transition('uploading', 'started', end_date=now):
                self.enqueue_run('PluginInstanceUploadJob', moved_to='uploading')
            return

        # the task that moves it on has a task of its own register the files, on the
        # queue of registrations
        if self.c_plugin_inst.transition('registeringFiles', 'started', end_date=now):
            self.enqueue_registration()

    #: how many times the registration asks the remote how the job ended, a few seconds
    #: apart, before it gives up
    REMOTE_STATUS_TRIES = 3

    def copies_unextpath_objects(self):
        """
        Whether registering the output copies into it every object under the paths of
        the 'unextpath' parameters (an in-network remote with 'filesystem' storage) rather
        than writing a link file per path.
        """
        return self.pfcon_client.pfcon_innetwork and self.storage_env == 'filesystem'

    def registers_at_most(self, max_files):
        """
        Whether registering the output registers ``max_files`` files at most, as far as
        storage tells before the registration fetches anything from the remote. It
        counts the files the plugin wrote (an in-network remote's are in storage already)
        and those the registration adds to them (see register_output_files_on_success):
        for each path of the 'unextpath' parameters, a copy of every object under it or
        one link file (copies_unextpath_objects), and for a 'ts' plugin a copy of every
        object of its input instances' outputs (its filters can only leave some out). It
        counts objects, not bytes. Each listing asks for one object more than the count
        has room for, so the answer costs a few requests whatever the output's size.
        False when the remote sends the output as a zip, not in storage yet, and when a
        'ts' input holds a link file, whose target the registration copies too.
        """
        if not self.pfcon_client.pfcon_innetwork:
            return False

        unextpath_parameters_dict, _ = self.get_plugin_instance_path_parameters()
        unextpaths = [path for value in unextpath_parameters_dict.values()
                      for path in value.split(',')]
        plg_inst_ids, _, _ = self.get_ts_plugin_instance_parameters()
        inputs = PluginInstance.objects.filter(
            pk__in=[int(inst_id) for inst_id in plg_inst_ids]).select_related(
            'output_folder')

        count = 0
        # an output is a folder: its path with a slash names nothing else
        prefixes = [(self.c_plugin_inst.get_output_path() + '/', False)]
        if self.copies_unextpath_objects():
            prefixes += [(path, False) for path in unextpaths]
        else:
            count += len(unextpaths)
        prefixes += [(inst.get_output_path() + '/', True) for inst in inputs]

        for prefix, is_input in prefixes:
            if count > max_files:
                break
            objs = self.storage_manager.ls(prefix, limit=max_files - count + 1)
            if is_input and any(obj.endswith('.chrislink') for obj in objs):
                return False
            count += len(objs)
        return count <= max_files

    def register_output(self):
        """
        Register the output files of the plugin instance, which is in 'registeringFiles'
        (a status check moved it there when its remote job ended), and end it:
        'finishedSuccessfully' or 'finishedWithError' as the remote says the job ended
        (the latter however far registering its files got), or 'cancelled' when
        registering the files of a job that succeeded failed, or the remote does not say
        the job ended, as long as it is still registering files (a cancel meanwhile
        wins), with its remote cleanup.

        It may run more than once, one after another (a task redelivered after its worker
        died, the next attempt after a soft time limit) or at once (redelivered while it
        ran): each run claims the registration with a token of its own, the newest wins,
        and only the run that owns it writes the final status; an older run stops before
        its next batch of files. What a run writes before is the same whatever the runs:
        a run that follows another resumes it, inserting only the files without a row,
        and link files are written again.
        """
        token = self._registration_token = self._claim_registration()
        started = time.monotonic()
        # the total of what this run registers: a run again counts every file again
        self.c_plugin_inst.size = 0
        self._expected = set()
        self._links_written = set()
        self._files_registered = 0
        remote_status = self._remote_job_status()

        if self.registration_overtaken():
            # no fetch either (on fslink the remote's listing removes the link files of
            # the output folder, which the other run writes)
            final = 'cancelled'
        elif remote_status == 'finishedSuccessfully':
            final = self.register_output_files_on_success()
        elif remote_status == 'finishedWithError':
            final = self.register_output_files_on_error()
        else:
            if remote_status is not None:
                logger.error(f'[CODE10,{self.str_job_id}]: Got {remote_status} status '
                             f'from remote while registering files')
                self.c_plugin_inst.error_code = 'CODE10'
            final = 'cancelled'

        ended = self._end_registration(final, token)

        if ended is None:
            outcome = 'a newer run owns it'
        else:
            outcome = (f'it ends {final}' if ended
                       else f'it is {ended.status} already, which stays')
        logger.info('Registered %d output files and %d link files (%d bytes) of job %s in '
                    '%.1f s: %s', self._files_registered,
                    len(self._links_written), self.c_plugin_inst.size, self.str_job_id,
                    time.monotonic() - started, outcome)

    def give_up_registration(self, error_code):
        """
        Cancel the instance, still registering files, with ``error_code``: its
        registration cannot finish. A run that a newer one has taken over leaves the
        instance to that one. Returns the ``StatusWrite``, or None when it left it.
        """
        token = self._registration_token
        if token is not None and not PluginInstanceLock.objects.filter(
                plugin_inst_id=self.c_plugin_inst.pk, owner_token=token).exists():
            logger.info(f'A newer run of the registration of job {self.str_job_id} owns '
                        f'it: this one cancels nothing')
            return None
        return self.cancel_exec(error_code, 'registeringFiles')

    def _claim_registration(self):
        """
        Make this run the owner of the instance's registration, whose record keeps when
        the first run started, and return the token that says so. A record there already
        says that an earlier run started it, which this one resumes (``_resume``).
        """
        token = secrets.token_hex(16)
        (_, created) = PluginInstanceLock.objects.update_or_create(
            plugin_inst_id=self.c_plugin_inst.pk, defaults={'owner_token': token})
        self._resume = not created
        return token

    def _remote_job_status(self):
        """
        How the remote says the plugin job ended, or None (with CODE02) when it does not
        answer after REMOTE_STATUS_TRIES tries.
        """
        job_id = self.str_job_id

        for attempt in range(self.REMOTE_STATUS_TRIES):
            try:
                return self._get_status(JobType.PLUGIN, job_id)['compute']['status']
            except PfconRequestException as e:
                logger.error(f'[CODE02,{job_id}]: Error getting plugin job status at '
                             f'pfcon url -->{self.pfcon_client.url}<-- while registering '
                             f'files (try {attempt + 1}), detail: {str(e)}')
                if attempt + 1 < self.REMOTE_STATUS_TRIES:
                    time.sleep(5)

        self.c_plugin_inst.error_code = 'CODE02'
        return None

    def registration_overtaken(self):
        """
        Whether a newer run or a cancel has taken this run's registration since its claim,
        logged when so: the run then writes nothing more (no files, folders, links or
        copies, and no attempt of its own again). Never for a registration that claimed
        nothing (not through register_output).
        """
        if self._registration_token is None or PluginInstance.objects.filter(
                pk=self.c_plugin_inst.pk, status='registeringFiles',
                lock__owner_token=self._registration_token).exists():
            return False

        logger.info(f'The registration of job {self.str_job_id} was cancelled or taken '
                    f'over: this run writes nothing more')
        return True

    def _end_registration(self, final, token):
        """
        End the instance with ``final``, its size and error code and its remote cleanup
        armed, if this run still owns the registration and the instance is still
        registering files; the final status is then logged and the remote cleanup's first
        job goes out. When a cancel won, its cleanup is armed again: it may have deleted
        the output folder before this run inserted its files. Returns the ``StatusWrite``,
        or None when a newer run owns the registration.
        """
        fields = {'size': self.c_plugin_inst.size, **ARM_REMOTE_CLEANUP}
        if self.c_plugin_inst.error_code:
            fields['error_code'] = self.c_plugin_inst.error_code

        # the claim of a newer run waits for this lock, and this for its claim
        with transaction.atomic():
            owner = PluginInstanceLock.objects.select_for_update().filter(
                plugin_inst_id=self.c_plugin_inst.pk, owner_token=token).first()
            ended = (self.c_plugin_inst.transition(final, 'registeringFiles', **fields)
                     if owner else None)

        if owner is None:
            logger.info(f'A newer run of the registration of job {self.str_job_id} owns '
                        f'it: this one writes nothing')
        elif ended:
            self.log_final_status()
            self._submit_remote_cleanup()
        elif ended.status == 'cancelled':
            self.schedule_remote_cleanup(rearm=True)
        return ended

    def register_output_files_on_success(self):
        """
        Fetch output file data/metadata from pfcon, verify/unpack files in storage,
        handle special path parameters and register all output files in the DB. Returns
        the instance's final status.
        """
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(f'Sending job data file request to pfcon url -->{pfcon_url}<-- '
                    f'for job {job_id}')
        try:
            if self.pfcon_client.pfcon_innetwork:
                job_output_path = self.c_plugin_inst.get_output_path()
                job_file_content = self._get_job_json_data(job_id, job_output_path)
            else:
                job_file_content = self._get_job_zip_data(job_id)
        except PfconRequestException as e:
            logger.error(f'[CODE03,{job_id}]: Error fetching data file from pfcon '
                         f'url -->{pfcon_url}<--, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE03'
            return 'cancelled'  # giving up

        try:
            self._receive_output(job_file_content)
            job_file_content = None  # what it lists is expected: not held twice

            if self.registration_overtaken():
                return 'cancelled'  # what follows writes links and copies

            logger.info('Copying local output files for job %s in file '
                        'storage', job_id)
            # upload files from unextracted path parameters
            d_unextpath_params, _ = self.get_plugin_instance_path_parameters()
            if d_unextpath_params:
                if self.copies_unextpath_objects():
                    self._handle_unextpath_parameters_innetwork_filesystem(
                        d_unextpath_params)
                else:
                    self._handle_unextpath_parameters(d_unextpath_params)

            # upload files from filtered input instance paths ('ts' plugins)
            if self.c_plugin_inst.plugin.meta.type == 'ts':
                d_ts_input_objs, tf = self.get_ts_plugin_instance_input_objs()
                self._handle_ts_unextracted_input_objs(d_ts_input_objs, tf)

            self._register_output_files()  # register output files in the DB
        except Stopped:
            return 'cancelled'  # overtaken: the final status is another's to write
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            self._log_unreported_failure()
            return 'cancelled'  # giving up
        return 'finishedSuccessfully'

    def _receive_output(self, job_file_content):
        """
        Record that the output data came back, and take what the remote sent: the job
        JSON file of an in-network remote, which lists the files it wrote in storage, or
        the zip file of another remote, whose files are uploaded to storage. Either way
        the registration expects those files.
        """
        self._data_fetched()

        if self.pfcon_client.pfcon_innetwork:
            self.expect_json_files(job_file_content)
        else:
            logger.info('Uploading remote output files for job %s to file storage',
                        self.str_job_id)
            self.unpack_zip_file(job_file_content)

    def _log_unreported_failure(self):
        """
        Log the exception that stopped the registration of the output files, with its
        traceback, unless the step that failed logged it with an error code of its own.
        """
        if not self.c_plugin_inst.error_code:
            logger.exception(f'Error while registering the output files of job '
                             f'{self.str_job_id}')

    def _data_fetched(self):
        """
        Record in the instance's summary that its output data came back, as long as it
        is still registering files.
        """
        summary = self.c_plugin_inst.summary
        summary['pullPath']['status'] = True
        self.c_plugin_inst.update_if_status('registeringFiles', summary=summary)

    def _get_job_json_data(self, job_id, job_output_path, timeout=500):
        """
        Get job json data from a remote in-network pfcon service.
        """
        try:
            json_content = self.pfcon_client.get_plugin_job_json_data(job_id, 
                                                                      job_output_path,
                                                                      timeout)
        except PfconRequestInvalidTokenException:
            logger.info(f'Auth token has expired while getting json data for plugin job'
                        f' {job_id} from pfcon url -->{self.pfcon_client.url}<--')
            self._refresh_compute_resource_auth_token()
            json_content = self.pfcon_client.get_plugin_job_json_data(job_id, 
                                                                      job_output_path,
                                                                      timeout)
        return json_content

    def _get_job_zip_data(self, job_id, timeout=9000):
        """
        Get job zip data from a remote pfcon service.
        """
        try:
            zip_content = self.pfcon_client.get_plugin_job_zip_data(job_id, timeout)
        except PfconRequestInvalidTokenException:
            logger.info(f'Auth token has expired while getting zip data for plugin job '
                        f'{job_id} from pfcon url -->{self.pfcon_client.url}<--')
            self._refresh_compute_resource_auth_token()
            zip_content = self.pfcon_client.get_plugin_job_zip_data(job_id, timeout)
        return zip_content

    def register_output_files_on_error(self):
        """
        Fetch output file data/metadata from pfcon, verify/unpack files in storage and 
        register all output files in the DB, as far as it goes. Returns the instance's
        final status, 'finishedWithError'.
        """
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(f'Sending job data file request to pfcon url -->{pfcon_url}<-- '
                    f'for job {job_id}')
        try:
            if self.pfcon_client.pfcon_innetwork:
                job_output_path = self.c_plugin_inst.get_output_path()
                job_file_content = self._get_job_json_data(job_id, job_output_path)
            else:
                job_file_content = self._get_job_zip_data(job_id)
        except PfconRequestException as e:
            logger.error(f'[CODE03,{job_id}]: Error fetching data file from pfcon '
                            f'url -->{pfcon_url}<--, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE03'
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
        return 'finishedWithError'

    def handle_undefined_status(self):
        """
        Handle the 'undefined' status returned by the remote compute.
        """
        job_id = self.str_job_id
        logger.error(f'[CODE10,{job_id}]: Got undefined status from remote')
        # from the status the status check checked
        self.cancel_exec('CODE10', self.c_plugin_inst.status)

    def _register_output_files(self):
        """
        Register the output files the registration expects (those the remote wrote or
        sent, and the copies this run made), with their sizes, in batches of rows
        (core.registration), as one walk of the output folder in storage finds them:
            - CUBE's own link files, which have rows already, are left as they are;
            - any other link file is refused and deleted (CODE07 when that fails): a
              plugin may not write one, which a later job would follow;
            - on filesystem storage, anything that is neither a regular file nor a
              folder (a symbolic link, a FIFO...) is refused and deleted the same way: a
              link can point anywhere, another user's files included. A file expected
              at its path, or under it, is skipped: it is not missing;
            - objects the registration does not expect are not registered.
        When files are missing and the walk met names with commas, the objects are
        renamed (sanitize_obj_names) and walked again at once, which finds them under
        their new names. Files still missing are looked for again by walks a few seconds
        apart (listing_tries: a listing of object storage, or of a network filesystem,
        may lag the writes), for a minute after the first. Files missing after the last
        walk fail the registration, with CODE14; a listing that fails ends it with
        CODE15. A run that resumes an earlier one inserts only the
        files without a row. The size of the files registered is added to the
        instance's.
        """
        job_id = self.str_job_id
        logger.info('Registering output files with job %s', job_id)

        if self.registration_overtaken():  # no renames, folders or rows of its own
            return

        output = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner
        registrar = FileRegistrar(UserFile, owner, FolderIndex(output, owner),
                                  resume=self._resume,
                                  should_stop=self.registration_overtaken)
        try:
            self._find_expected_files(output, registrar)
            registrar.close()
        finally:
            self._files_registered = registrar.files
            self.c_plugin_inst.size += registrar.bytes

        if self._expected:
            err_msg = f'Missing {len(self._expected)} files in storage'
            logger.error(f'[CODE14,{job_id}]: Inconsistency between received '
                         f'output and storage, detail: {err_msg}')
            self.c_plugin_inst.error_code = 'CODE14'
            raise ValueError(err_msg)

    def _find_expected_files(self, output, registrar):
        """
        Walk the output folder until it has found every file expected, or listing_tries
        has no try left, or another run has taken the registration over
        (_register_output_files says what a walk does, and when the objects are renamed
        and walked again: on each try that met names to rename, since a later listing
        may show more of them).
        """
        links = set(ChrisLinkFile.objects.filter(fname__startswith=output + '/')
                    .order_by().values_list('fname', flat=True))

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
        """
        One walk of the output folder: each expected file it finds goes to ``registrar``
        and out of the files expected, a link file that is not CUBE's (``links``) is
        refused, and so is what is neither a regular file nor a folder. The files
        expected at or under such a path are no longer expected (``_skip_refused``),
        but for a name that renaming gives a file the walk met. Returns whether it met
        names that renaming would change.
        """
        start, refused, renamed = len(output) + 1, set(), set()

        for obj in self._listed(output):
            path = obj.path[start:]

            if isinstance(obj, IrregularFile):
                self._refuse(obj.path, 'symbolic link or special file')
                refused.add(sanitized_path(path))
            elif obj.path in links:
                continue
            elif path.endswith('.chrislink'):
                self._refuse(obj.path, 'link file')
            elif sanitized_path(path) != path:
                renamed.add(sanitized_path(path))
            elif path in self._expected:
                self._expected.remove(path)
                registrar.add(obj.path, obj.size)

        if refused - renamed:
            self._skip_refused(refused - renamed)
        return bool(renamed)

    def _skip_refused(self, refused):
        """
        Take out of the files expected those at a path in ``refused`` or under it: a
        symbolic link to a folder hides what a file list names under it. One set lookup
        per expected file and per folder above it.
        """
        def under(path):
            while path:
                if path in refused:
                    return True
                path = parent_path(path)
            return False

        self._expected = {path for path in self._expected if not under(path)}

    def _listed(self, folder):
        """
        The objects a walk of ``folder`` lists, and what it meets that is neither a
        regular file nor a folder (``IrregularFile``, on filesystem storage only); a
        listing that fails is logged and raised, with CODE15. An error in the caller's
        handling of an object is the caller's: it never reaches this generator.
        """
        try:
            yield from self.storage_manager.walk(folder, irregular=True)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(f'[CODE15,{self.str_job_id}]: Error while listing storage '
                         f'files in {folder}, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE15'
            raise

    def _refuse(self, path, what):
        """
        Delete what the plugin wrote at ``path`` in the output folder and may not write
        (``what`` names it in the logs: a link file, a symbolic link...), which a later
        job would read or follow. Deleting a symbolic link deletes the link, never what
        it points to. One that cannot be deleted is a security relevant state: the
        registration fails, with CODE07. One that another run of the registration
        deleted is no failure (``delete_obj``).
        """
        job_id = self.str_job_id
        logger.warning(f'Refusing to register {what} -->{path}<-- produced by job '
                       f'{job_id}; deleting it from storage')
        try:
            self.storage_manager.delete_obj(path)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(f'[CODE07,{job_id}]: Error while deleting unauthorized {what} '
                         f'{path} from storage, detail: {str(e)}')
            self.c_plugin_inst.error_code = 'CODE07'
            raise
