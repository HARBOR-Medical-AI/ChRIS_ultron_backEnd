# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

CUBE (ChRIS Ultron BackEnd) is the Django/DRF backend of the ChRIS medical-compute platform.
Stack: Django 6.0 (pinned `<6.1`), DRF, PostgreSQL 18, Celery (Dragonfly as the Redis-compatible
broker and shared cache), django-channels + NATS for live PACS progress, uvicorn in production.
The HTTP API at `/api/v1/` speaks `application/vnd.collection+json` first, plain JSON second.

The Django project root is `chris_backend/` (bind-mounted into the container at
`/opt/app-root/src`). Everything else at the repo root is packaging, compose, CI, and the
`benchmarks/` harness (its own `pyproject.toml`/`uv.lock`, built from its own context).

## Commands

Everything runs in containers through `just`. Never call `docker compose` directly: the justfile
injects `UID`/`GID`, the engine socket, and the storage-override compose files.

```shell
just                      # = just dev: start services, migrate, register plugins/users (chrisomatic), attach
just up / just down       # (re)create / stop services; `just nuke` also wipes volumes and job containers
just build && just up     # required after changing Dockerfile, pyproject.toml, or uv.lock
just pull                 # pull the images of the services CUBE depends on, pfcon's two included
just logs [service]

just test-unit            # manage.py test --exclude-tag integration
just test-integration     # manage.py test --tag integration (needs pfcon + plugin images)
just test-all
just test <label...>      # Django test labels, e.g. just test feeds.tests.test_views
                          #   or just test feeds.tests.test_views.FeedListViewTests.test_feed_list_success
just test-coverage        # full suite under coverage + report
just test-unit-coverage   # writes chris_backend/coverage.xml (what CI uploads to Codacy)

just shell / just bash    # Django shell / bash inside the chris container
just run <cmd>            # docker-compose run --rm chris <cmd>
just makemigrations / just migrate   # makemigrations then formats every Python file git lists

just openapi > /dev/null        # CI fails on ANY drf-spectacular warning or error
just openapi-split > /dev/null  # same, with SPECTACULAR_SPLIT_REQUEST=true

just check                # build, then format-check, lint, typecheck and scripts-test, as CI's
                          #   Checks job
just format               # Ruff's default style on every Python file git lists
just format-check         # what `just format` would change, as a diff; exit 1 if anything
just lint                 # every issue of every Python file: Bandit, pyflakes, dodgy and Pylint as
                          #   Codacy runs them, Ruff's docstring rules and scripts/comments.py;
                          #   exit 1 on any, 2 if a tool failed (scripts/lint.py)
just lint-fix [--unsafe]  # Ruff's fixes for the pyflakes and docstring-layout issues, then lint
just typecheck            # mypy with [tool.mypy]; tests and migrations left out
just scripts-test         # scripts/test_*.py, in the dev image (no stack)
just audit                # known advisories of both lockfiles (CI: daily, never a gate)
just code-setup           # once per clone: .githooks/pre-push runs `just check` before a push

just lock                 # re-resolve both uv.lock files after editing a pyproject.toml
just lock-upgrade <pkg>   # bump one dependency
just lock-check           # fails if a lockfile is stale (CI's first job; Dockerfile uses uv sync --locked)

just set-storage s3|swift|fslink   # persist storage mode (.storage); default fslink
just prefer docker|podman          # persist engine choice (.preference)
just dev-uvicorn          # serve via ASGI on :8000 (runserver is WSGI and cannot serve WebSockets)

just bench-start / bench-run --tier smoke / bench-test / bench-down   # benchmarks/ harness
                          #   (bench-test: mypy with benchmarks/pyproject.toml, then pytest)
just bench-nuke           # bench-down, reap jobs, remove volumes (the dev stack's too)
```

The dev API is at http://localhost:8000/api/v1/ (superuser `chris`/`chris1234`, user
`cube`/`cube1234`). `uv sync` on the host is only for editor/LSP support; tests need the stack.
CI's `Checks` job runs `just check`'s four recipes, each even when one before it failed; the
tree must stay clean. Codacy still checks pull requests with its other tools (Opengrep,
ShellCheck, Hadolint, markdownlint...). Its own Bandit, Prospector and Pylint (on Python 3.14)
can also report what `just lint` misses. No CI job runs `just bench-test`: the pre-push hook
does when a push changes `benchmarks/`.

## Testing conventions

- Runner is Django's `manage.py test` (not pytest). Integration tests are marked
  `@tag('integration')`; they talk to the real pfcon service and run real plugin containers.
  Tests marked `@tag('compose')` check how the compose stacks run PostgreSQL
  (`postgres/cube.conf`); add `--exclude-tag compose` to run the suite against any other server.
- Tests that exercise Celery use `TransactionTestCase` and start an in-process worker with
  `celery.contrib.testing.worker.start_worker(celery_app)`. In their `tearDown`,
  `core.tests.celery_worker.finish_worker_tasks()` waits for the running task. The test runner
  (`core/testrunner.py`) sets `task_routes=None` for the whole run, so tasks land on the
  default `celery` queue, which is reserved for tests (see `core/celery.py`), and fails the
  run when a test publishes to any other queue (a running stack would consume it). It also
  gives the cache a key prefix of the run's own (`cube-test-<hex>`) and terminates leftover
  DB connections so the test database can be dropped (only when the run set up a test
  database).
- `core/tests/test_cache.py` runs against the stack's cache server (`chris-cache`, database
  0), which a running dev stack also uses: its tests use names of their own and short
  TTLs, and never call `cache.clear()` or `SCRIPT FLUSH`, which can wedge a Dragonfly that is
  running scripts. Its `CacheProxy` takes the server away mid-test (stopped or hung).
- `core.storage.helpers.mock_storage(target_settings)` swaps the storage backend for a temp
  directory. `core/tests/test_swiftmanager.py` and `test_s3manager.py` need the matching
  `just set-storage` environment. CI runs the integration tests with fslink and with S3, never
  with Swift.
- A test that submits a real job calls `self.addCleanup(job.delete_all_remote_containers)` before
  any assertion, or its containers stay in the engine until `just nuke`.
- Test fixtures create users directly with `User.objects.create_user`; the `chris` superuser and
  root folders already exist because `core/apps.py` creates them on `post_migrate`.
- The plugin-instance and feed list views have a test built on
  `core.tests.query_counts.QueryCountAssertionsMixin` (`assertQueriesPerListItem`): it fails when
  a view's query count grows with the rows it serializes (N+1), beyond any per-row cost the test
  states (the descendant walk's one query per node). Their detail views use `assertNumQueries`.
  Give the added rows every relation the serializer reads, or a missing join goes unnoticed.

## Comments and docstrings

- Comment why, not what. Code that explains itself gets no comment.
- Docstrings follow PEP 257: a one-line imperative summary on the line of the opening quotes.
- A function of 5 code lines or fewer gets a one-line docstring, if any. It says what the function is for, without repeating names from its own code.
- Sentences: aim for 20 words and one comma; the checks refuse more than 25 words or 2 commas.
  Comment blocks: 3 lines at most.
- A method that overrides one of a base class carries `@override` (`typing`). mypy requires
  it where it sees the base; add it by hand on an untyped one (Celery, channels,
  django-auth-ldap). Tests and migrations go without it. Its docstring says what the method
  does, not that it overrides.
- Run `just check` before reporting work as done.

## Architecture

### Settings and entry points
- `config/settings/common.py` holds app/DRF/spectacular config; `local.py` (dev, `DEBUG=True`,
  hard-coded service hostnames that match compose network aliases: `chris_dev_db`,
  `pfcon.remote`, `nats`, `chris-broker`, `chris-cache`, `lldap`), `production.py`
  (everything via `get_secret` from env; missing vars raise `ImproperlyConfigured`),
  `benchmark.py` (local + env-driven DB pool), and `typecheck.py`, which only mypy's Django
  plugin reads: it gives placeholders to the settings that CUBE reads from
  `django.conf.settings` and only `local.py` and `production.py` set. A new one goes there
  too. Both `local` and `production` verify the storage
  connection at import time, and the cache's with
  `core.cache.verify_cache_connection`, which raises only for a wrong configuration and only
  warns when the cache server does not answer or is a full Dragonfly, so CUBE starts without it.
- `manage.py` and `core/celery.py` default to `config.settings.local`; `config/asgi.py`
  defaults to `production`. The ASGI app routes HTTP to Django and WebSockets through
  `core/websockets/` (token-in-query-string auth).
- `config/urls.py` mounts `core.api` under `/api/`, the admin-only plugin/compute-resource API
  under `/chris-admin/api/v1/`, and the drf-spectacular schema views. `core/api.py` is the single
  URL table for every app's views; serializers' `HyperlinkedRelatedField`s reference its names.

### Collection+JSON API pattern
- Views are DRF generic views. Every list view overrides `list()` to append a `queries` block
  (derived from the sibling `.../search/` view's `FilterSet`) and a write `template` via
  `collectionjson.services`. `FilterSet`s live in each app's `models.py` next to the model.
- `collectionjson/renderers.py` turns hyperlinked fields into `links`; `core.middleware.
  ResponseMiddleware` renders unhandled exceptions as Collection+JSON 500s in production (re-raises
  under `DEBUG`).
- OpenAPI: `get_queryset` methods guard with `if getattr(self, "swagger_fake_view", False)`;
  schema fix-ups live in `*/spectacular_hooks.py` and are listed in `SPECTACULAR_SETTINGS`.
- The plugin-instance and feed views fetch the related objects their serializer reads for every
  item in the list query: `PluginInstance.add_serializer_relations` (`select_related` over the
  model's `SERIALIZER_RELATIONS`, or `PARTIAL_SERIALIZER_RELATIONS` for the partial serializer)
  and `Feed.add_jobs_status_count`. A list built in Python (the descendants walk) uses
  `prefetch_serializer_relations` on its page instead. `PluginInstanceSerializer` reads its ids
  from the FK columns (`ReadOnlyField()` named `<fk>_id`), so they need no join.
- Auth: DRF token (`/api/v1/auth-token/`), basic, and session. File downloads and
  WebSockets use short-lived, single-use `downloadtokens` (JWT signed with a key
  derived from `SECRET_KEY`, see `core/utils.py`), passed as `?download_token=` (`?token=`
  for WebSockets). The superuser named `chris` is special-cased everywhere
  (`core.permissions.IsOwnerOrChris`, `core.models.user_can_access_obj`).

### Virtual filesystem (`core/models.py`)
- `ChrisFolder` (unique `path`, parent chain auto-created on save), `ChrisFile` (`fname` is the
  storage key), and `ChrisLinkFile` (`.chrislink` pointing at another path). Each carries owner,
  `public`, and per-user/per-group `r`/`w` permission tables. `validate_path_access` is the single
  path-authorization rule; use it rather than re-deriving access.
- Roots created on `post_migrate`: `home`, `SHARED`, `PUBLIC`, `PIPELINES`, `SERVICES/PACS`.
  `users.models.UserProxy.save` builds `home/<user>/{uploads,feeds}` plus `public`/`shared`
  link files for every new user (also via `CustomLDAPBackend`). Groups `all_users` and
  `pacs_users` gate access.
- Subtypes are proxies/subclasses of `ChrisFile`: `UserFile` (`home/...`), `PACSFile`
  (`SERVICES/PACS/...`), `PipelineSourceFile`. The `filebrowser` app exposes the tree generically.
  `post_delete` receivers delete the storage object, so deleting a model row deletes bytes:
  one for files, link files and their proxies (`Core.ready` connects it to each), and a
  folder's, which deletes the folder's tree at once. When a deletion starts at a folder
  (`origin`), the files and folders under it skip their own storage calls, left to that
  folder's receiver (`_under_deleted_folder`); `ChrisFolder.delete_contents` empties a
  folder the same way. These receivers log storage errors rather than raise them. The
  receivers of feeds, plugin instances, PACS and pipeline source files delete what goes
  with a deleted row through `delete_related`.
- Storage backends are behind `core.storage.StorageManager` (Swift, S3, filesystem) chosen by
  `STORAGE_ENV`; get one with `connect_storage(settings)`. Files are immutable (WORM).
  A path names an object or a folder on every backend, the folder only when it ends with
  a slash: Swift and S3 list by raw prefix, and `ObjectStorageManager._tree` keeps their
  path operations from reaching `feed_10` for `feed_1` (`in_tree` is the rule for other
  code). Deleting what is not there is no error. `walk(folder)` streams a folder's
  objects with their sizes, and `core.registration` inserts a tree's folders and files
  in batches, as a plugin instance's output registration does. On filesystem storage an
  object is a regular file and no operation follows a symbolic link (a plugin can write
  one pointing anywhere): listings leave symbolic links out, a path through one names
  nothing or raises (`crosses_link`), and a registration deletes what in an output is
  neither a regular file nor a folder. `path_in_use` refuses such a path, and one in the
  output folder of a plugin instance whose job may still run (`in_running_output`); a
  folder that holds such an output cannot be moved (`holds_running_output`).

### Shared cache (`core/cache.py`)
- `CACHES['default']` is Django's `RedisCache` on a Dragonfly of its own, `chris-cache`,
  apart from the broker `chris-broker` (database 0 Celery, 1 reserved for event streams):
  `KEY_PREFIX` `cube`, 0.5 s socket timeouts, no retries. It runs with `--cache_mode` (evicts
  when full) and no snapshot (starts empty), so anything in it may vanish. `LOCATION` comes
  from `CUBE_CACHE_URL` (local and benchmark, default `redis://chris-cache:6379/0`) or the
  required `CACHE_URL` (production); both move the URL's credentials into `OPTIONS` with
  `split_credentials`, because Celery's settings dump (`celery report`, `inspect conf`) masks
  a password under its own key but not one inside the URL. The start-up check refuses, among
  the mistakes its docstring lists, the broker's host and port as written (whatever the
  database; an IP or an alias gets past it), socket timeouts in the URL outside (0, 5] s,
  and a server that refuses the helpers' two scripts (it loads and runs each once on keys
  of the helpers' namespace). A server that does not answer only gets a warning, as do most
  TLS mistakes (a TLS-only Dragonfly answers a plain-text URL's password with an error,
  which is refused).
  The code speaks only the Redis protocol: Redis 7+ and Valkey 8 pass
  `core.tests.test_cache` too; for them, the compose service needs `--maxmemory`, an
  `allkeys-*` policy and no persistence (see the comment on `chris-cache`).
- Coordinate processes through its helpers rather than a Redis client of your own:
  `acquire_lock`/`release_lock` (the release checks the owner's token), `mark_once`/
  `clear_mark`, and `acquire_slot`/`release_slot`, a bounded counter of expiring leases (a
  Lua script on a sorted set). TTLs are seconds, applied in milliseconds.
- The helpers fail open: when the cache does not answer or refuses a command, an acquire
  returns a degraded `Lease` and `mark_once` returns true, so what they guard must be safe to
  run twice. When it does not answer each process skips it for 5 s, then lets one call try it
  while the others keep skipping until that call's outcome is known; it logs a WARNING when an
  outage starts and every 5 minutes while it lasts, and one INFO when the cache answers again,
  and replays the releases and clears it could not send, at most 256 per helper call in one
  pipeline. An error reply (out of memory, a key of the wrong type) is logged at ERROR
  and does not count as an outage (it ends one: the cache answered); the ones redis-py raises
  as connection errors (authentication, loading, too many clients) do.
- Django's `RedisCache` builds a new connection pool, and so a new connection, for each request
  of the API (Django ticket #35651); Celery workers keep one per process.

### Feeds, plugin instances, and job orchestration
- A `Feed` is a DAG of `PluginInstance`s. Plugin types: `fs` (creates a feed), `ds` (one
  `previous`), `ts` (topological, multiple parents listed in its `plugininstances` string param).
  `PluginInstance.save` creates the feed and the output `ChrisFolder` at
  `home/<owner>/feeds/feed_<id>/<plugin>_<id>/.../data`; the folder is only null transiently.
- `PluginInstance.filter_visible_to_user` filters a plugin-instance queryset down to what a user
  may read (public feed, feed owner, feed shared with the user or one of their groups; `chris`
  sees all). It matches the feed against a subquery, so a feed shared several times doesn't
  repeat rows. List views use it rather than re-deriving the lookup; single instances are
  checked by the permission classes in `plugininstances/permissions.py`.
- Status state machine in `plugininstances/enums.py` (`created → waiting → copying → scheduled →
  started → uploading → registeringFiles → finishedSuccessfully | finishedWithError |
  cancelled`); a cancel through the API (PUT, or the DELETE of an active instance) cancels
  its descendants too, finished ones included (`plugininstances.utils.
  cancel_plugin_instance_tree`), while a job or task that cancels an instance leaves its
  waiting children to the beat, which cancels them. `plugininstances.utils.run_if_ready`
  decides whether a new instance runs now or waits on its parents; a registration that ends an
  instance `finishedSuccessfully` schedules the ready waiting instances of its feed at once,
  and the `periodic` beat tasks in `plugininstances/tasks.py` advance the rest, poll running
  ones, and cancel stuck ones. Several tasks can act on one instance at once, so only
  `PluginInstance.transition` (and `cancel`, which arms the remote cleanup in the same
  UPDATE when the row is in a status with a remote job, `REMOTE_JOB_STATUSES`) writes
  `status`: a conditional UPDATE from the statuses the writer expects, after
  which only the winner does what follows (a guard test in
  `plugininstances/tests/test_transitions.py` refuses the other writes it can see). A task
  that alone moves the instance on from that status goes out through `tasks.
  publish_or_cancel`, which cancels it with CODE01 when the task cannot be published. Other
  fields go through `update_if_status`, the remote cleanup through
  `move_remote_cleanup`/`arm_remote_cleanup`; never save an instance whole.
- CUBE builds a `ts` instance's output itself (its container is not given its inputs),
  in the registration, once the walk has found the files the plugin wrote, which keep
  their paths (`plugininstances/services/assembly.py`). `TopologicalMerge` walks each input's output and the paths its
  link files lead to (`InputWalker`). `LinkTargets` checks each distinct path once and
  refuses (CODE17) one the owner may not access or whose tree meets the output; one whose
  objects are read is also refused when it is in the output of an instance whose job may
  still run (`plugininstances.enums.may_write_output`, which `path_in_use` shares), and
  so is an input's output that holds one. A path in a feed's folder (`in_feed_folder`),
  but not in an output, is read only within the output folders found when it was
  checked, without those whose job may still run (left out with what they hold, and a
  warning), and is refused when one it reads holds such an output; any other path is
  read whole and refused when it holds one. `OutputAssembly` copies a chunk at a time
  (`StorageManager.copy_objs`) and writes link files
  (`core.registration.LinkFileRegistrar`); both are registered with the plugin's own
  files. The 'unextpath' parameters' copies and links go through `OutputAssembly` too.
- Remote execution goes through pfcon via `plugininstances/services/`: `abstractjobs.
  PluginInstanceJob` handles auth-token refresh and job id prefixing; `PluginInstanceAppJob`,
  `PluginInstanceCopyJob`, `PluginInstanceUploadJob`, `PluginInstanceDeleteJob` are the
  concrete flows. `ComputeResource` flags
  (`compute_innetwork`, `compute_requires_copy_job`, `compute_requires_upload_job`) select which
  jobs run. Post-terminal cleanup is tracked separately in `remote_cleanup_status`. Errors are
  logged and stored as `CODEnn` codes on the instance.
- Celery: one queue per class of task (`submit`, `status`, `register`, `register_large`,
  `delete`, `cleanup`, `pacs`, `periodic`) in one table in `core/celery.py` (`TASK_QUEUES`),
  which also sets each class's time limits (`CUBE_CELERY_TIME_LIMITS_<QUEUE>`), the late
  acknowledgement of the registrations under the broker's visibility timeout, and the beat
  schedule (`CUBE_CELERY_POLL_INTERVAL`). Route a task there, never with `queue=` at a call
  site: the test run's `task_routes=None` cannot send such a task to `celery`, so it reaches
  the real queue (a running stack consumes it), and the test runner fails the run only if a
  test publishes it. Compose runs `worker-mains` (`submit,status`), `worker-register`
  (`register`), `worker-heavy` (`register_large,delete`), `worker-background`
  (`cleanup,pacs`), `worker-periodic` and `celery-scheduler` (django-celery-beat
  DatabaseScheduler); oxidicom publishes to `pacs` (`OXIDICOM_QUEUE_NAME`). The status checks
  go out through `core.tasks.DedupedTask.enqueue_once` (one pending per instance), a
  registration is a task of its own (`register_plugin_instance_output`), which sends one of
  more than `CUBE_CELERY_REGISTER_FAST_MAX_FILES` files (counted by bounded listings,
  `PluginInstanceAppJob.registers_at_most`), or one that reaches its 5-minute soft time
  limit, on to `register_large`, and `manage.py queuestats` shows the backlog.
- Deletion of feeds, folders, plugin instances, and PACS series is asynchronous:
  `AsyncDeletableModel.mark_deletion_pending()` then a `delete_*` task; the tasks are idempotent
  and record failures in `deletion_status`/`deletion_error`.

### Plugins, pipelines, workflows
- Plugins are registered from a ChRIS-store-style JSON representation through the
  `/chris-admin/api/v1/` API, the Django admin, or `plugins/services/manager.py` (CLI). In dev,
  chrisomatic (`chrisomatic/chrisomatic.yml`) registers the `host` compute resource, users, and
  the plugin list on every `just`. `chrisomatic/postscript.yml` is an optional larger set.
  `just bench-start` registers the benchmark's workload plugins instead from the committed,
  digest-pinned `benchmarks/chrisomatic/benchmark.yml` (or another file there it is given, such
  as a git-ignored `*.local.yml`), and
  the harness refuses to run unless CUBE holds exactly those registrations
  (`benchmarks/envelope.md` § "Pinned workload plugin versions").
- `Pipeline` = template graph of `PluginPiping`s with default piping parameters; a `Workflow`
  instantiates it into plugin instances (`workflows/_types.py` resolves per-node overrides).
  `core/graph.py` provides the DAG/cycle checks. `plugins/fields.py` defines `CPUInt`/`MemoryInt`
  (values like `1000m`, `512Mi`).

### PACS and DICOMweb
- `pacsfiles`: `PACS`, `PACSQuery`/`PACSRetrieve` (sent to pfdcm via `pacsfiles/services.py`),
  `PACSSeries`, `PACSFile`. oxidicom writes files to storage and then calls the
  `register_pacs_series` Celery task. Retrieval progress is streamed from NATS using LONK
  (`pacsfiles/lonk.py`) over the WebSocket route `v1/pacs/ws/` and the SSE view `v1/pacs/sse/`.
- `dicomweb`: `PACSStudy` and `PACSInstance` index rows for QIDO-RS, populated at ingest by
  `dicomweb.tasks.index_pacs_instance`; study counters are maintained by signals with `F()`
  updates and rely on `pg_trgm` (threshold set per connection via `DATABASES OPTIONS`).

## Gotchas

- `postgres/cube.conf` is the `db` server's configuration file: both compose files start it
  with `-c config_file=/etc/postgresql/cube.conf` (the benchmark override repeats that command
  line and adds `-c` flags), so the file replaces initdb's and restates `listen_addresses` and
  the locale lines. After editing it, restart the whole stack, not `db` alone (CUBE's pools
  would keep dead connections). `work_mem` there is why `db` needs `shm_size`.
- Keep the broker and the cache apart: one Dragonfly has one memory limit and one eviction
  policy for all its logical databases, so a full cache in the broker's server would refuse
  Celery's writes, and `--cache_mode` there would evict Celery queues. The broker `chris-broker`
  never evicts and snapshots to the `chris_broker_data` volume when it stops, one snapshot
  (`--dbfilename=dump`) overwritten each time (queues survive restarts); `chris-cache` evicts
  and keeps nothing (its `/data` is a tmpfs). `CUBE_BROKER_IMAGE` and `CUBE_CACHE_IMAGE`
  replace their images; the command lines are Dragonfly's. `cache.clear()` flushes the cache's
  whole database whatever the key prefix. Dragonfly's Lua scripts may only touch the keys they
  declare.
- Python 3.12 is named in `.python-version` (for uv and editors), both Dockerfiles, the `uv`
  image of `docker-compose.yml` and the README: change them together.
- `pyproject.toml` constraints are lower bounds; `uv.lock` is the source of truth. Django is
  capped `<6.1` because django-celery-beat 2.9 requires it. After any pyproject change run
  `just lock` and commit the lockfile, otherwise CI and the image build fail.
- `chris_backend/__version__.py` is a placeholder that CI overwrites from the git tag; do not
  edit it by hand.
- Codacy (`gh/HARBOR-Medical-AI`) fails a pull request on any new issue. Its Pylint passes no
  `--rcfile`, so a root `pylintrc`, `.pylintrc`, `setup.cfg` or `[tool.pylint]` would change
  what it reports. Its Bandit reads `[tool.bandit]` of `pyproject.toml`, which leaves test
  folders out. Silence a false positive with `# nosec <ID> - <reason>`, a dodgy one with a
  bare `# noqa` before it (`# noqa  # nosec ...`: Prospector ignores a noqa followed by
  anything but another comment), or, for Opengrep, whose ~1,400 rules `just lint` doesn't run,
  `nosemgrep` in a comment on the reported line. `scripts/lint.py` copies Codacy's 80 Pylint
  rules; keep them in step with its standard.
- The `README.md` "Documentation" section (Sphinx under `docs/`) is marked outdated upstream; the
  OpenAPI schema generated by `just openapi` is the current API reference.
- `PFCON_VERSION` in `.env` pins pfcon and its op-job image to one release. After a pfcon release,
  change it in a pull request, so that CI tests the new release.
- When a service changes, update the README's diagram. Edit `ChRIS_architecture.drawio` in
  `docs/assets/`, then export each theme there, to a file of its own:
  `drawio -x -f svg -t --embed-svg-fonts false --theme light -o ChRIS_architecture.svg ChRIS_architecture.drawio`,
  and the same with `--theme dark -o ChRIS_architecture_dark.svg`.
- `docker-compose.yml` comments flag hostnames and ports that are hard-coded in
  `config/settings/local.py`, `chrisomatic/*.yml`, `benchmarks/chrisomatic/*.yml` and, for the
  two Dragonfly services, the benchmark harness; change them together.
- Both Dockerfiles bind-mount `pyproject.toml`/`uv.lock` (`RUN --mount=type=bind`), so
  Podman must be 5.4 or above: `just check-builder` (a dependency of `build` and the
  `bench-*` recipes that build) refuses older Podman, and its comment says why. CI runs on
  `ubuntu-26.04` (Podman 5.7), a version the README supports. On Ubuntu 26.04 the action's
  `githubActions/main.js` adds a missing AppArmor rule for `pasta` before a podman run.
- `UID`/`GID` in the compose files (every `user: ${UID}:${GID}`, and pfcon's
  `CONTAINER_USER`) come from `just get-user`: the invoking user's ids, except `0:0` under
  rootless Podman, where container root is the invoking user and any other uid cannot write
  into the checkout.
