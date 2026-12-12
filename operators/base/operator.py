from abc import ABC, abstractmethod
import subprocess
import functools
from typing import Tuple
import inspect
from pathlib import Path
import sys
import shlex
import os
import json
import urllib.request
from urllib.parse import quote
import time
import re
import http
from datetime import datetime
import base64
from typing import Any

ENGINES = ['docker', 'singularity']
SERVICE_PORT = 5000
PATH_FRAGMENT_TO_IGNORE = '/_'
RED = "\033[91m"
GREEN = "\033[92m"
RESET = "\033[0m"

class Operator(ABC):

    def set_context(self, context):
        self.context = context

    def get_supported_arguments(self) -> dict[str, bool]:
        '''Returned dict specifies which framesense arguments 
        are supported (True) by this operator.
        A True filter means that both the -f filter argument
        and the -e exclude argument are supported.'''
        return {
            'filter': False,
            'verbose': False,
            'redo': False,
            'skip': False,
        }

    def get_unsupported_arguments(self):
        ret = []
        for arg_name, is_supported in self.get_supported_arguments().items():
            if not is_supported and self._get_framesense_argument(arg_name):
                ret.append(arg_name)
        # the -e exclude argument is governed by the same support flag as the -f filter one
        if not self.get_supported_arguments().get('filter', False) and self._get_framesense_argument('exclude'):
            ret.append('exclude')
        return ret

    def apply(self):
        self._before_apply()

        try:
            collection = self.get_service_collection()
            if collection:
                ret = self._serve(collection)
            else:
                ret = self._apply()
        finally:
            # _after_apply stops the service; it is called from a finally clause b/c
            # errors handled by _error() exit the process through sys.exit() and
            # would otherwise leave the service running behind this process,
            # its port bound by an orphaned process
            self._after_apply()

        return ret

    def _serve(self, collection):
        self._log(f'Service running over collection {collection["id"]}. Press CTRL C to stop.')
        ret = self._call_service_processor(None, collection['attributes']['path'])
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt as e:
            self._log('Service interrupted by keyboard')
        return ret

    def _before_apply(self):
        self.stop_service()
        self._build_container_image()

        self._load_parameters()
        self.display_parameters()
        self._share_parameters_with_container()

    def _load_parameters(self):
        ret = {}

        # get operator default params
        params_path = Path(self._get_operator_folder_path() / 'params.json')
        if params_path.exists():
            operator_name = self._get_operator_name()

            ret = self.read_json(params_path)
            
            # override with collections-level params
            collections_params = self.context['collections_meta'].get('params', {}).get(operator_name, {})
            for k, v in collections_params.items():
                if k not in ret:
                    self._error(f'Parameter `{k}` is defined your collections file but not supported by the operator. {",".join(ret.keys())}')
                else:
                    ret[k] = v

            # override with environment params
            for k, v in ret.items():
                v2 = os.getenv(f'{operator_name}_{k}'.upper(), None)
                if v2 is not None:
                    target_type = type(v)
                    if target_type is not type(None):
                        ret[k] = target_type(v2)
                    else:
                        ret[k] = v2
        
        self.transform_keys_with_suffix(ret)

        self.params = ret
        return ret

    def display_parameters(self):
        for k, v in self.params.items():
            v_str = json.dumps(v)
            self._log(f'{k[:15]:<15}= {v_str[:60]}')

    def _share_parameters_with_container(self):
        params = self.params

        if params:
            app_path = self._get_operator_folder_path() / 'app'
            if app_path.exists():
                container_params_path = app_path / 'params.json'
                self.write_json(container_params_path, params)

    @abstractmethod
    def _apply(self):
        return None

    def _after_apply(self):
        self.stop_service()

    def _get_operator_folder_path(self) -> Path:
        # /home/u/src/prj/tools/framesense/operators/make_shots_scenedetect
        return Path(inspect.getfile(type(self))).parent

    def _get_operator_name(self) -> str:
        return self._get_operator_folder_path().name
    
    def _get_container_image_name(self):
        ret = None
        
        operator_name = self._get_operator_folder_path().name

        engine = self._detect_installed_container_engine()

        if engine == 'docker':
            ret = f'framesense/{operator_name}'

        if engine == 'singularity':
            ret = self._get_singularity_folder_path() / f'{operator_name}.sif'

        return ret

    def _get_container_name(self, suffix=''):
        operator_folder_path = self._get_operator_folder_path()
        ret =  f'framesense_{operator_folder_path.name}'
        if suffix:
            ret += '_' + suffix
        return ret

    def _build_container_image(self):
        '''Builds a docker image from the operator's Dockerfile.
        Does nothing if Dockerfile not found.
        '''
        operator_folder_path = self._get_operator_folder_path()
        dockerfile_path = operator_folder_path / 'Dockerfile'
        if dockerfile_path.is_file():

            engine = self._detect_installed_container_engine()

            image_name = self._get_container_image_name()

            self._log(f'Update {engine} image {image_name}')

            if engine == 'singularity':

                # singularity_image_path = operator_folder_path / f'operator.sif'
                singularity_image_path = image_name

                if not singularity_image_path.is_file() or (
                    singularity_image_path.stat().st_mtime < dockerfile_path.stat().st_mtime
                ):
                    if singularity_image_path.is_file():
                        singularity_image_path.unlink()

                    # first convert the Dockerfile to a Singularity.def
                    res = self._run_command([
                        'spython',
                        'recipe',
                        dockerfile_path,
                    ])

                    # see gh-12
                    singularity_definition_content = self._convert_singularity_definition(
                        res.stdout, 
                        dockerfile_path.parent
                    )

                    singularity_definition_path = Path(f'{str(image_name).rstrip(".sif")}.def')
                    singularity_definition_path.write_text(singularity_definition_content)

                    # then build the image

                    # This works without logging into a remote endpoint
                    # But requires privileged access, not met on HPC infrastructure.
                    # For presonal machine.
                    singularity_build_method = '--fakeroot'
                    if self._is_logged_into_singularity_remote():
                        singularity_build_method = '--remote'

                    res = self._run_command([
                        'singularity',
                        'build',
                        # singularity can easily run out space on /tmp
                        # b/c of nvidia and torch python packages
                        '--tmpdir', self._get_framesense_tmp_path(),
                        singularity_build_method, 
                        singularity_image_path,
                        singularity_definition_path
                    ])                

            if engine == 'docker':
                self._run_command([
                    engine,
                    'build',
                    '-t', image_name,
                    '--progress', 'quiet',
                    operator_folder_path
                ])

    def _get_framesense_tmp_path(self):
        ret: Path = self.context['framesense_folder_path'] / 'tmp'
        if not ret.exists():
            ret.mkdir(exist_ok=True)
        return ret
    
    def _is_logged_into_singularity_remote(self):
        '''As of OCt 2026, default singularity cloud service cloud.sylabs.io 
        has been discontinued. Causing this command to return an error.'''        
        ret = False

        res = self._run_command(['singularity', 'remote', 'status'], skip=True)

        if "logged in as" in res.stdout.lower():
            ret = True

        return ret

    def _start_service_in_operator_container(self, command_args: list[str], binding: Tuple[Path, Path] = None, same_user=False, port_mapping=None, wait_for_message=''):
        if self.service:
            # we can't reuse it b/c the bindings could be different
            self.stop_service()

        self._log(f'Launching service in container...')
        self.service = self._run_in_operator_container(command_args, binding, same_user=same_user, port_mapping=port_mapping, is_service=True)
        self._log(f'Waiting for service...')
        
        os.set_blocking(self.service.stdout.fileno(), False)  # Now readline() will be non-blocking
        os.set_blocking(self.service.stderr.fileno(), False)  # Now readline() will be non-blocking
        
        # TODO: set a timeout
        # start = time.time()
        self.service_output = ''
        i = 0
        while True:
            # this is blocking call (NOT, see above)
            line = self.service.stdout.readline()
            # todo: wait for port instead
            if line:
                i += 1
                self.service_output += line
                if wait_for_message in line:
                    # needed when we stop & start again to avoid operator fetching to fail
                    time.sleep(1)
                    self._log(f'Service is running...')
                    break
            else:
                time.sleep(0.5)

                if self.service.poll() is not None:
                    outs, errs = self.service.communicate()

                    if errs:
                        info = errs
                    elif outs:
                        info = outs
                    elif self.service.returncode != 0:
                        info = self.service_output
                    
                    self._error(f'Service launch failed (status: {self.service.returncode}): {info}')

    def _is_service_running(self):
        ret = False

        res = None

        engine = self._detect_installed_container_engine()
        if engine == 'docker':
            res = self._run_command([engine, 'ps'])
        if engine == 'singularity':
            service_name = self._get_container_name('service')
            res = self._run_command([engine, 'instance', 'list', service_name])
        
        if res:
            ret = self._get_container_name('service') in res.stdout

        return ret
    
    def stop_service(self):
        if self._is_service_running():
            service_name = self._get_container_name('service')

            self._log(f'Stopping service {service_name}...')

            engine = self._detect_installed_container_engine()

            if engine == 'docker':
                command_args = [
                    engine,
                    'stop',
                    service_name
                ]

            if engine == 'singularity':
                command_args = [
                    engine,
                    'instance',
                    'stop',
                    service_name
                ]

            res = self._run_command(command_args)
            # print(res)

        self.service = None
        self.service_output = ''
        self.service_collection_path = None
    
    def _call_service_processor(self, input_file_path: Path, collection_path: Path, skip=False):
        ret = {
            'error': 'unknown error',
            'result': [],
        }

        # current_time = datetime.now()
        # iso_string = current_time.strftime("%Y-%m-%d-%M-%S-%f")

        binding = [
            collection_path, 
            '/data'
        ]

        command_args = [
            'python',
            'processor.py',
            'serve'
        ]

        if self.service_collection_path != str(collection_path):
            # Do NOT use same_user for parakeet b/c host user can vary
            # Docker build could create dynamically, but not needed
            self._start_service_in_operator_container(command_args, binding, same_user=False, port_mapping=[SERVICE_PORT, SERVICE_PORT], wait_for_message='Serving Flask app')
            self.service_collection_path = str(collection_path)

        # send request to localhost:5000/process?input_path=frame_file_path

        # command_args = [
        #     'python',
        #     'processor.py',
        #     frame_file_path
        # ]

        # res = self._run_in_operator_container(command_args, binding, same_user=True)

        # response = json.loads(res.stdout)

        if input_file_path:
            input_file_path_in_container = binding[1] / input_file_path.relative_to(binding[0])
            
            self._log(input_file_path.relative_to(binding[0]))
            response = self._fetch_json(self._make_service_process_url(input_file_path_in_container))

            error = response.get('error', '')
            if not error:
                ret = response
            else:
                stack = response.get('stack', '')
                if stack:
                    self._debug(f'Processing service returned error. Stack = \n\n{stack}')
                if skip:
                    self._warn(f'Processing service returned error. Input = {input_file_path}; Error = {error}. Continuing anyway.')
                    ret = response
                else:
                    self._error(f'Processing service returned error. Input = {input_file_path}; Error = {error}.')

        return ret

    def _make_service_process_url(self, input_file_path_in_container: Path):
        ret = f'http://localhost:{SERVICE_PORT}/process?input_path={quote(str(input_file_path_in_container))}'
        return ret

    def _run_in_operator_container(self, command_args: list[str], binding: tuple[Path, Path] = None, same_user=False, port_mapping=None, is_service=False, share_network=False, skip=False) -> subprocess.CompletedProcess[str] | subprocess.Popen:
        return self._run_in_container(self._get_container_image_name(), command_args, binding, same_user, port_mapping, is_service, share_network=share_network, skip=skip)

    def _run_in_container(self, container_image_name, command_args: list[str], binding: tuple[Path, Path] = None, same_user=False, port_mapping=None, is_service=False, share_network=False, skip=False) -> subprocess.CompletedProcess[str] | subprocess.Popen:
        '''Runs a command in a new container.
        command_args: list of items
            the first is the command to pass to the container
            the rest are arguments to the command

        Returns:
        - non-service → subprocess.CompletedProcess[str]
        - service → subprocess.Popen
        
        TODO: rewrite, it has gradually become hard to understand; many scenarios are covered
        TODO: clearer to completely separate singularity from docker? two different sub-functions?
        TODO: pass the image name in a separate argument, rather than at the beginning of command_args
        '''
        engine = self._detect_installed_container_engine()

        command_args = command_args[:]

        engine_command_args = [engine]
        
        if engine == 'docker':
            engine_command_args.append('run')
        if engine == 'singularity':
            if is_service:
                engine_command_args += ['instance', 'start']
            else:
                engine_command_args.append('exec')

        # to ensure that all files are writable by the current user
        # but... not all images will like this (1000 may not exist there)
        # and the current user on host is not always 1000
        if same_user and engine == 'docker':
            engine_command_args += ['--user', f'{os.getuid()}:{os.getgid()}']

        # bindings b/w host & container paths
        bindings = []

        # user-defined binding
        if binding:
            bindings.append(binding)

        # bind ./app to /app
        app_folder_path = self._get_operator_folder_path() / 'app'
        if app_folder_path.is_dir():
            bindings.append([
                app_folder_path,
                '/app'
            ])

            if engine == 'singularity' and not is_service:
                engine_command_args += [
                    '--pwd',
                    '/app'
                ]
        
        # hugging face cache
        hf_cache_path: Path = self.context['framesense_folder_path'] / 'hf_cache'
        if not hf_cache_path.exists():
            hf_cache_path.mkdir(exist_ok=True)
        bindings.append([
            hf_cache_path,
            '/hf_cache'
        ])

        # user-defined binding
        for abinding in bindings: 
            mounted_path = abinding[0].absolute().resolve()

            command_args = [
                str(abinding[1] / a.relative_to(mounted_path)) if isinstance(a, Path) and a.is_relative_to(mounted_path) else a
                for a in command_args
            ]
        
            engine_command_args += self._get_bind_args(engine, mounted_path, abinding[1])
        
        if engine == 'docker':
            engine_command_args.append('--rm')

            if port_mapping:
                engine_command_args += ['-p', f'{port_mapping[0]}:{port_mapping[1]}']
                # TODO: port mapping for singularity?
            
        if engine == 'docker':
            if self.does_docker_support_gpu():
                engine_command_args += ['--gpus', 'all']

            if share_network:
                engine_command_args += ['--network=host']

        if engine == 'singularity':
            # enables GPU support
            engine_command_args += ['--nv']

        service_name = self._get_container_name('service')

        if is_service:
            if engine in ['docker']:
                engine_command_args += ['--name', service_name]
            
        engine_command_args.append(container_image_name)

        if is_service and engine in ['singularity']:
            # after the image name
            engine_command_args.append(service_name)

            # we need two separate calls to singularity:
            # one to start the container as an instance
            # e.g. singularity instance start -B /home/X/src/prj/tools/framesense/tests/collections/hollywood:/data -B /home/jeff/src/prj/tools/framesense/operators/scale_frames_sssabet/app:/app /home/X/src/prj/tools/framesense/singulary/scale_frames_sssabet.sif framesense_scale_frames_sssabet_service
            self._run_command(engine_command_args)

            # a second to launch the service within the instance
            # e.g. singularity exec --pwd /app instance://framesense_scale_frames_sssabet_service python server.py server

            service_args = []
            if app_folder_path.is_dir():
                service_args = ['--pwd', '/app']

            return self._run_service([
                'singularity',
                'exec'] + service_args + [                
                f'instance://{service_name}',
            ] + command_args)
        else:
            engine_command_args += command_args        

            if is_service:
                return self._run_service(engine_command_args)
            else:
                return self._run_command(engine_command_args, skip=skip)

    def _get_bind_args(self, engine, mounted_path, container_path):
        '''Returns the engine arguments binding a host path to a container path.
        A singularity -B value is a comma-separated list of binds, so the paths with a comma in them
        use the --mount flag instead, with its source field quoted following the CSV rules'''
        ret = None

        if engine == 'docker':
            ret = ['-v', f'{mounted_path}:{container_path}']
        
        if engine == 'singularity':
            if ',' not in str(mounted_path) and '"' not in str(mounted_path):
                ret = ['-B', f'{mounted_path}:{container_path}']
            else:
                src = str(mounted_path).replace('"', '""')
                ret = ['--mount', f'type=bind,"src={src}",dst={container_path}']

        return ret

    def _run_command(self, command_args: list[str], skip=False) -> subprocess.CompletedProcess[str]:
        res = None

        command_as_string = shlex.join([str(a) for a in command_args])

        self._debug(f'running command: {command_as_string}')

        error_message = f'Execution of the command has failed: {command_as_string}'

        try:
            # cwd is needed for singularity build from .def (with relative path in COPY)
            res = subprocess.run(command_args, capture_output=True, text=True, cwd=self._get_operator_folder_path())
            if res.returncode > 0:
                self._log('[START COMMAND ERROR--------------------')
                self._log(res.stderr)
                self._log('END COMMAND ERROR----------------------]')
                if skip:
                    self._warn(f'{error_message} Continuing anyway.')
                else:
                    self._error(error_message)
        except Exception as e:
            self._log(f'{error_message}', 'ERROR')
            raise e
        
        return res

    def _run_service(self, command_args: list[str]):
        # TODO: remove code duplication with _run_command
        ret = None

        command_as_string = shlex.join([str(a) for a in command_args])

        self._debug(f'running command: {command_as_string}')

        error_message = f'Execution of the command has failed: {command_as_string}'

        try:
            # TODO: error managment
            ret = subprocess.Popen(
                command_args, 
                cwd=self._get_operator_folder_path(), 
                stdout=subprocess.PIPE, 
                stderr=subprocess.PIPE, 
                text=True
            )
        except Exception as e:
            self._log(f'{error_message}', 'ERROR')
            raise e
        
        return ret

    @functools.lru_cache()
    def _detect_installed_container_engine(self, ignore_if_not_found=False):
        ret = os.getenv('FRAMESENSE_CONTAINER_ENGINE', None)

        if ret is not None:
            return ret

        for engine in ENGINES:
            try:
                output = subprocess.check_output([engine, '--version'])
                ret = engine
                break
            except subprocess.CalledProcessError:
                pass
            except FileNotFoundError:
                pass

        if not ret and not ignore_if_not_found:
            self._error(f'Container engine is not installed. Please install one of these applications: {", ".join(ENGINES)}.')
        
        return ret

    def _get_singularity_folder_path(self) -> Path:
        ret = self._get_framesense_folder_path() / 'singularity'
        if not ret.exists():
            ret.mkdir()
        return ret
    
    def _get_framesense_folder_path(self) -> Path:
        return self.context['framesense_folder_path']
    
    def _error(self, message):
        self._log(message, status='ERROR')

    def _warn(self, message):
        self._log(message, status='WARN')

    def _debug(self, message):
        if self._is_debug():
            self._log(message, status='DEBUG')

    def _log(self, message, status='INFO'):
        now = datetime.now()
        color_code = ''
        color_reset = '\033[0m'
        
        color_codes = {
            'INFO': '',
            'ERROR': '\033[91m',
            'WARN': '\033[38;5;208m',
            'DEBUG': '\033[90m',
        }

        color_code = color_codes[status]

        print(
            f'{color_code}{now.hour:02d}:{now.minute:02d}:{now.second:02d}.{int(now.microsecond / 10e5)} [{status:<5}] [{self._get_operator_name()}] {message}{color_reset}', 
            file=sys.stderr if status == 'ERROR' else sys.stdout
        )
        if status == 'ERROR':
            sys.exit(1)

    def _is_verbose(self):
        return bool(self._get_framesense_argument('verbose'))

    def _is_redo(self):
        return bool(self._get_framesense_argument('redo'))

    def _is_skip(self):
        return bool(self._get_framesense_argument('skip'))

    def _get_framesense_argument(self, arg_name, default=''):
        ret = getattr(self.context['command_args'], arg_name, default)
        return ret

    def _sluggify(self, string):
        return re.sub(r'\W+', '-', str(string).lower()).strip('-')

    def _get_video_file_path(self, parent_folder_path: Path, direct_child_only=False):
        video_extensions = [".mp4", ".mkv"]        
        
        pattern = '**/*'
        if direct_child_only:
            pattern = '*'
        videos = [
            p for p in parent_folder_path.glob(pattern) 
            # TODO: if p.suffix.lower() in video_extensions
            if any(
                p.suffix.lower() == ext 
                for ext in video_extensions
            ) and not PATH_FRAGMENT_TO_IGNORE in str(p.absolute())
        ]
        
        return max(videos, key=lambda v: v.stat().st_size) if videos else None
    
    def _is_path_selected(self, path: Path):
        ret = True
        if PATH_FRAGMENT_TO_IGNORE in str(path.absolute()):
            return False
        filter = self._get_filter_expression(path)
        if filter:
            filters = [f.lower() for f in filter.split('|') if f.strip()]
            ret = any(f in str(path).lower() for f in filters)
        exclude = self._get_exclude_expression()
        if ret and exclude:
            excludes = [e.lower() for e in exclude.split('|') if e.strip()]
            ret = not any(e in str(path).lower() for e in excludes)
        return ret

    def _get_filter_expression(self, path: Path):
        '''Returns the filter expression, after resolution of a filter name declared under the filters attribute of the collection the path belongs to'''
        ret = self._get_framesense_argument('filter')

        if ret:
            col = self._get_collection_of_path(path)
            named_filters = col.get('attributes', {}).get('filters', {}) if col else {}

            if ret in named_filters:
                expression = named_filters[ret]
                if not isinstance(expression, str):
                    self._error(f"The value of filter `{ret}` in collection `{col['id']}` should be a string.")
                ret = expression

        return ret

    def _get_exclude_expression(self):
        '''Returns the exclude expression, a pipe-separated list of keywords'''
        ret = self._get_framesense_argument('exclude')
        return ret

    def _get_collection_of_path(self, path: Path):
        '''Returns the collection which path contains the given path, None if there is none'''
        ret = None

        for col in self.context['collections']:
            col_path = col['attributes'].get('path', None)
            if col_path and path.is_relative_to(col_path):
                ret = col
                break

        return ret

    def _read_data_file(self, data_file_path: Path, is_data_dict=False):
        ret = {}

        if data_file_path.is_file():
            ret = self.read_json(data_file_path)
        
        if not ret:
            ret = {}

        data_type = dict if is_data_dict else list 
        if not isinstance(ret.get('data', None), data_type):
            ret['data'] = data_type()
        if not isinstance(ret.get('meta', None), data_type):
            ret['meta'] = {}
            
        return ret

    def _write_data_file(self, data_file_path: Path, content: dict):
        self.write_json(data_file_path, content)

    # def _get_operator_parameters(self):
    #     # deprecated
    #     return self._get_framesense_argument('parameters')

    def _fetch_json(self, url):
        try:
            self._debug(f'fetching: {url}')
            res = urllib.request.urlopen(url)
        except urllib.error.URLError as e:
            error_message = e.read()
            error_message = error_message.decode('utf-8')
            self._debug(f'fetch error: {error_message}')
            self._error(f'error while fetching {url}, {str(e.reason)}')
        except http.client.RemoteDisconnected as e:
            self._error(f'error while fetching {url}, {str(e)}')

        content = res.read().decode('utf-8')
        return json.loads(content)

    def _is_debug(self):
        ret = self.context.get('debug', False)
        return ret

    def _convert_singularity_definition(self, definition: str, base_path: Path) -> str:
        lines = []

        # See gh-12, we convert the source paths under %files to absolute paths
        #
        # COPY app/requirements.txt /models/requirements.txt
        #
        # app/requirements.txt is relative to the Dockerfile in Docker.
        # But in singularity we need to convert it to absolute paths
        # to build it without error with a remote container engine.
        # With --fakeroot build, the paths are relative to the current dir.
        # With --remote, relative paths don't work (unless file in the current dir)
        #
        # %file app/requirement.txt /molels/requirements.txt
        #
        # =>
        #
        # %file /absolute/path/to/app/requirement.txt /models/requirements.txt
        #
        def make_path_absolute(match):
            # e.g. app/requirements.txt
            ret = Path(match.group(1))

            if not ret.is_absolute():
                ret = base_path / ret

            return str(ret)

        section = ''
        for line in definition.split('\n'):
            if line.strip().startswith('%'):
                section = line.strip()[1:]
            else:
                if section == 'files':
                    line = re.sub(r'^(?:\s*)(\S+)', make_path_absolute, line)
            
            lines.append(line)

        ret = '\n'.join(lines)

        return ret

    def does_docker_support_gpu(self):
        ret = False
        cuda_visible_devices = os.environ.get("CUDA_VISIBLE_DEVICES", None)
        if cuda_visible_devices != '':
            command_args = ['docker', 'run', '--rm', '--gpus', 'all', 'alpine']
            res = subprocess.run(command_args, capture_output=True, text=True, cwd=self._get_operator_folder_path())
            ret = res.returncode == 0

        return ret

    def read_json(self, file_path: Path):
        return json.loads(file_path.read_text())

    def write_json(self, file_path: Path, content):
        file_path.write_text(json.dumps(content, indent=2))

    def get_param(self, name, default=None) -> Any:
        return self.params.get(name, default)

    def set_param(self, name, value):
        self.params[name] = value
        self._share_parameters_with_container()

    def _parse_dirty_json(self, dirty_json):
        'Convert dirty json to a pythons structure. Handles different formattings.'
        ret = dirty_json
        if isinstance(dirty_json, str):
            # json_blocks = re.sub(r'(?s)```json\b(.*)```', r'\1', dirty_json)
            json_blocks = re.sub(r'(?s)^.*?```json\b(.*)```.*?$', r'\1', ret)
            clean_json = json_blocks.strip(' \n')
            if (clean_json.startswith('{') and clean_json.endswith('}')) or (clean_json.startswith('[') and clean_json.endswith(']')):
                try:
                    ret = json.loads(clean_json)
                except json.decoder.JSONDecodeError:
                    self._warn(f'Invalid JSON format: {ret}')
                    pass
            if isinstance(ret, str):
                # the answer could not be parsed as a single json structure: some answers
                # are paragraphs of text (possibly with json-looking fragments), ending with the json structure
                trailing_json = self._parse_trailing_json(clean_json)
                if trailing_json is not None:
                    ret = trailing_json
        return ret
    
    def _parse_trailing_json(self, text: str):
        '''Returns the array or object ending the text, tolerating a trailing ``` fence, None if the text does not end with one'''
        ret = None

        clean_text = text.rstrip().removesuffix('```').rstrip()
        decoder = json.JSONDecoder()

        for match in re.finditer(r'[{\[]', clean_text):
            try:
                value, end = decoder.raw_decode(clean_text, match.start())
            except json.decoder.JSONDecodeError:
                continue
            if not clean_text[end:].strip():
                ret = value
                break

        return ret

    def transform_keys_with_suffix(self, data):
        suffix = '_MULTILINES'

        def transform_func(v):
            ret = v
            if isinstance(v, list):
                ret = '\n'.join(ret)
            return ret

        if isinstance(data, dict):
            keys = list(data.keys())
            for key in keys:
                val = data[key]
                if key.endswith(suffix):
                    val = transform_func(val)
                    data[key[:-len(suffix)]] = val
                    del data[key]
                self.transform_keys_with_suffix(val)
        elif isinstance(data, list):
            for item in data:
                self.transform_keys_with_suffix(item)
    
    def get_service_collection(self):
        '''Return the collection a service should run on.
        None if no service should be running.'''    
        ret = None

        collection_id = self._get_framesense_argument('serve', default=None)

        if collection_id:
            for col in self.context['collections']:
                if col['id'] == collection_id:
                    ret = col
            if ret is None:
                self._error(f'no collection with id "{collection_id}"')

        return ret

    def send_prompt_to_openai_api_from_params(self, media_path:Path=None, collection_path:Path=None):
        '''
            media_path: path to an image or a video (mp4)
        '''

        # Define your parameters and arguments
        # TODO: call  getter instead
        params = self.params

        api_base = self.get_param('api_base', 'http://localhost:11434/v1')
        ollama_host = self.get_param('ollama_host', '')
        if ollama_host:
            # backward compatibility with legacy parameter
            api_base = ollama_host.strip('/') +  '/v1'

        url = api_base.strip('/') + '/chat/completions'

        # is_thinking = bool(int(self.get_param('think', 0)))

        max_tokens = self.get_byte_size(self.get_param('max_tokens', '16k'))
        
        # works with Ollama's OpenAI API; other engines won't support that.
        # But ollama may need it so it loads model w/ enough context.
        # Default size depends on VRAM - https://docs.ollama.com/context-length
        context_length = self.get_byte_size(self.get_param('context_length', '4k'))
        reasoning_effort = self.get_param('reasoning_effort', 'none')
        is_thinking = reasoning_effort not in ['none', '', 'off', '0', None, 0, False]
        top_k = self.get_param('top_k', 20) # model only considers the top_k most likely next tokens        
       
        # https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create
        
        video_processor_options =  {
            # "fps": float(self.get_param('max_fps', 2)), # not read from here
            # "do_sample_frames": True,
            "size": {
                "longest_edge": self.get_byte_size(self.get_param('video_tokens', '12k')) * 2048, # 469762048,  # Enables 224k video tokens
                "shortest_edge": 4096
            },
            # "max_frames": 8100, # not read from here
        }
        
        # Construct the request payload
        payload = {
            'model': params['model'],
            'messages': [
                {
                    'role': 'user',
                    'content': [
                        {'type': 'text', 'text': params['prompt']},
                    ],
                },
            ],
            'max_tokens': max_tokens, # a limit on OUTPUT tokens # ! Deperacted according to OpenAI doc, max_completion_tokens
            'num_ctx': context_length, # only for Ollama which loads models dynamically according to total context
            'seed': self.get_param('seed', 42),
            # See model card on HF for recommended values
            'temperature': self.get_param('temperature', 0.7),
            'presence_penalty': self.get_param('presence_penalty', 0.5),
            'repetition_penalty': self.get_param('repetition_penalty', 1.1),
            'top_p': self.get_param('top_p', 0.95), # 
            'top_k': top_k, # here for sglang
            
            "reasoning_effort": reasoning_effort,
            'enable_thinking': is_thinking,

            'stream': False,  # Set to False to get a single JSON response
            
            # Ignored by vllm (as confirmed by its DEBUG log)
            'extra_body': {
                "separate_reasoning": True, # qwen, same as --reasoning-parser qwen3 
                "include_reasoning": False, # opposite of separate_reasoning but for vllm
                "top_k": top_k, # here for vllm
                # for qwen3.5+ video understanding, see Qwen3.5 card; for vllm but TODO: check for sglang
                "mm_processor_kwargs": video_processor_options,
            },
            "mm_processor_kwargs": video_processor_options,
            "media_io_kwargs": {
                "video": {
                    "fps": float(self.get_param('max_fps', 1.0)), 
                    "num_frames": -1, 
                    "max_frames": 15000, # number of seconds in the video (to support 1 fps): 8100-135m, 5400-90m, 3600-60m
                    # "max_frames": 768, # vllm/qwen default
                    "backend": "torchcodec", # vllm's default is opencv, which can segfault on 2^31-big video
                    "seek_mode": "exact", # exact|approximate; approximate would use info from headers
                }
            },
        }

        # Attach media to payload
        if media_path:
            is_media_video = Path(media_path).suffix in ['.mp4']
            message_content = payload['messages'][0]['content']
            if is_media_video:
                # TODO: check that API url is local; 
                # # can't afford to send large video files for every prompt.

                # "video_url" for vllm and sglang, "input_video" for llama-server
                # video_type = self.get_param('video_type', "video_url")
                # inference_engine = self.get_param('inference_engine', 'llama-server')
                inference_engine = self.get_param('inference_engine', 'vllm')
                video_type = 'input_video' if inference_engine == 'llama-server' else 'video_url'
                # "file:///cephfs/volumes/hpc_data_prj/dh_issa/ca337d95-d1b7-4efe-bfd9-6bb60ea0df32/issa/workshops/ws1/sample11/234552207.32/234552207.32.mp4"
                video_url = f"file://{media_path.relative_to(collection_path)}" if inference_engine == 'llama-server' else f"file://{media_path.absolute()}"
                # TODO: remove that hack for HPC scratch
                video_url = video_url.replace('/cephfs/volumes/hpc_data_prj/dh_issa/ca337d95-d1b7-4efe-bfd9-6bb60ea0df32/', '/scratch/prj/dh_issa/')
                message_content.insert(0, {
                    "type": video_type,
                    video_type: {
                        "url": video_url
                    }
                })
            else:
                # TODO: could pass a URL if inferer collocated
                image_base64 = base64.b64encode(Path(media_path).read_bytes()).decode('utf-8')
                message_content.insert(0, {
                    'type': 'image_url',
                    'image_url': f'data:image/png;base64,{image_base64}'
                })

        # Encode data to bytes
        data = json.dumps(payload).encode('utf-8')

        # Create and send the request
        req = urllib.request.Request(url, data=data, method='POST')
        req.add_header('Content-Type', 'application/json')
        api_key = self.get_param('api_key', 'unspecified')
        if api_key:
            req.add_header('Authorization', f'Bearer {api_key}')

        t0 = time.time()

        answer = ''
        res = None
        error = ''
        usage = {}
        try:
            with urllib.request.urlopen(req) as response:
                # Parse the JSON response
                res = response.read().decode('utf-8')
                # print(res)
                res = json.loads(res)

        except urllib.error.HTTPError as e:
            error = f"HTTP Error: {e.code} - {e.reason}"
            if '404' in error:
                self._warn(f'404 error returned by inferrence platform. Check validity of address ({url}) and availability or model ({params["model"]})')
            if '400' in error:
                self._warn(json.dumps(payload, indent=2))
                body = e.read().decode('utf-8')
                self._warn(json.dumps(json.loads(body), indent=2))

        except urllib.error.URLError as e:
            error = f"URL Error: {e.reason}"

        t1 = time.time()

        if res:
            usage = res.get('usage', {})
            # print(usage)
            error = 'Answer is missing from model response'
            if res.get('choices', None) is not None:
                first_choice = res['choices'][0]
                if first_choice['finish_reason'] == 'stop':
                    error = 'Answer is empty'
                    answer = first_choice['message']['content']
                    if answer:
                        error = ''
                else:
                    error = f'Incomplete response, reason: {first_choice["finish_reason"]}'
            
            if not answer:
                self._debug(json.dumps(res, indent=2))
                self._debug(json.dumps(payload, indent=2))

        payload['messages'] = []
        return {
            'error': error,
            'result': answer,
            'payload': payload,
            'usage': usage,
            'stats': {
                'duration_seconds': t1 - t0
            }
        }
        
    def get_byte_size(self, size):
        '''e.g. '4.5GB' -> 4718592 '''
        ret = 0
               
        units = ['', 'k', 'm', 'g', 't']
        match = re.match(r'^([\d.]+)\s*('+'|'.join(units)+')b?$', str(size).lower())
    
        if not match:
            raise ValueError(f"Invalid size format: '{size}'")
        
        ret = float(match.group(1))
        unit = match.group(2)
        
        ret = ret * (1024 ** units.index(unit))
        
        return int(ret)

    def get_duration_seconds_from_clip_path(self, clip_path):
        # eg. '00.00.00-6582-full.mp4' -> 6582
        ret = None

        match = re.search(r'\d+\.\d+\.\d+-(\d+)', str(clip_path))
        if match:
            ret = int(match.group(1))
        else:
            self._error(f'Can\'t extract duration from clip path: {str(clip_path)}')

        return ret

    def get_hhmmss(self, seconds):
        '''Formats a duration in seconds as HH:MM:SS'''
        hours = int(seconds // 3600)
        seconds %= 3600
        minutes = int(seconds // 60)
        seconds %= 60
        ret = f'{hours:02d}:{minutes:02d}:{int(seconds):02d}'
        return ret

    def get_clip_suffix(self, clip_path: Path) -> str:
        '''Returns the suffix of the clip folder name after its timecodes, 
        '' if there is none, 
        e.g. -full for 00.00.00-6582-full'''
        ret = ''

        match = re.match(r'^\d{2}\.\d{2}\.\d{2}-\d+(?P<suffix>-[^0-9].*)?$', clip_path.parent.name)
        if match and match.group('suffix'):
            ret = match.group('suffix')

        return ret

    def get_seconds_from_timecode(self, timecode):
        '''Converts a timecode into seconds; 
        accepts HH:MM:SS, MM:SS or plain seconds; None if invalid'''
        ret = None

        if isinstance(timecode, (int, float)):
            ret = int(timecode)
        else:
            match = re.match(r'^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[.,]\d+)?\s*$', str(timecode))
            if match:
                ret = int(match.group(1) or 0) * 3600 + int(match.group(2)) * 60 + int(match.group(3))

        return ret
