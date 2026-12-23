# Architecture Overview

`rqark-task` is the 24/7 scheduled-task worker of the RQArk Ecology System. It is a plain asyncio process (no HTTP server) that periodically claims scheduled agent runs from `rqark-data-cloud`, executes each run through `rqark-app` / `rqark-core` (optionally inside a Docker workspace provided by `rqark-sandbox`), and reports the terminal status (`ok`, `error`, `cancelled`) back to the data cloud.

## 1. Project Structure

```
rqark-task/
├── .github/workflows/            release.yml: multi-arch image build and push to GHCR on v* tags
├── docker/                       Dockerfile (Python 3.14 + uv) and entrypoint.sh
├── src/rqark_task/               Worker package
│   ├── loop.py                   TaskLoop: tick scheduling, claim, in-flight runs
│   ├── runner.py                 ClaimedRun, InternalClient, execute(), run_once()
│   ├── reaper.py                 reap_all(): sweeps stale worktrees from running sandboxes
│   ├── leader.py                 Redis-lease leader election
│   └── config.py / logging.py / memory.py / redis.py   Settings, logging, gc helpers, Redis pool
├── tests/                        Unit tests for leader, loop, memory, once and runner
├── main.py                       Entrypoint: --once/--limit, setup, freeze, serve or batch run
├── pyproject.toml                Metadata, dependencies, ruff/ty/pytest config
├── uv.lock                       Locked dependency graph
├── docker-compose.yml            Local compose (host docker socket, .env)
├── docker-compose.production.yml Production compose (rqark-project network, mem_limit)
├── .env                          Local development environment values
├── README.md                     Overview, configuration, run/deploy instructions
├── CONTRIBUTING.md               Commit, branch, PR, release conventions
├── AGENTS.md                     Agent/contributor rules
├── LICENSE                       MIT
└── .dockerignore / .gitignore / .python-version
```

## 2. High-Level System Diagram

```
                       +----------------------------+
                       |     rqark-data-cloud        |
                       |  /api/internal/tasks/claim  |
                       |  /api/internal/tasks/{id}/  |
                       |       runs/{run_id} (PATCH) |
                       +-------------+--------------+
                          ^          ^
       X-Internal-Token   |  claim   |  finalize
        (INTERNAL_TOKEN)  |  (POST)  |  (PATCH)
                          |          |
+-------------------------+----------+--------------------------------------+
| rqark-task container                                                    |
|                                                                         |
|  main.py --serve / --once                                               |
|      |                                                                  |
|      v                                                                  |
|  TaskLoop (loop.py) ---- tick every TASK_TICK_SECONDS ----+             |
|      |                                                    |             |
|      | only if LeaderLease.is_leader                       v             |
|      |  (Redis key 'tasks:leader', renewed every TTL/3)  InternalClient  |
|      |                                                    (httpx)        |
|      v                                                                  |
|  execute(run) (runner.py)                                               |
|      |                                                                  |
|      +-- _build_agent / _build_provider (rqark-app)                     |
|      +-- Workspace(run.user_id, image=SANDBOX_IMAGE)  [if SANDBOX_ENABLED]
|      |        |                                                         |
|      |        v                                                         |
|      |   sibling Docker container (via /var/run/docker.sock)           |
|      +-- RQArkDataCloudClient(api_key=run.actor_token)                  |
|      +-- AgentApp.chat(prompt) with TASK_RUN_TIMEOUT                    |
|      +-- LocalStream (bounded transcript buffer, TASK_STREAM_MAX_CHARS) |
|      +-- finally: save transcript on non-ok -> finalize -> close client |
|                  -> release_memory() (gc + malloc_trim)                 |
+-------------------------------------------------------------------------+
                          ^
                          | Redis (leader lease only)
                  +-------+--------+
                  |  Redis server  |
                  +----------------+

Optional trigger: cron `*/15 * * * * docker compose run --rm task --once --limit N`
(one-shot mode: claim a batch, execute sequentially, exit).
```

## 3. Core Components

### 3.1 main.py (Entrypoint)

- **Description**: Parses `--once` and `--limit`, sets up logging, calls `freeze()` (gc.freeze), then either runs `serve()` (start TaskLoop, wait for SIGINT/SIGTERM, stop loop) or `once(limit)` (claim one batch, execute sequentially, `release_memory()`, exit).
- **Technologies**: Python 3.14 standard library (`argparse`, `asyncio`, `signal`).
- **Deployment**: Container entrypoint `docker/entrypoint.sh` -> `.venv/bin/python main.py "$@"`; also run directly on the host via `uv sync && python main.py`.

### 3.2 TaskLoop (`src/rqark_task/loop.py`)

- **Description**: Owns the periodic tick. Skips claiming when the process is not the leader or when `DATA_CLOUD_URL`/`INTERNAL_TOKEN` is empty (logs once). Claims up to `free_slots()` runs (capped by `TASK_CONCURRENCY`), spawns one asyncio task per run. On stop, cancels the tick task and all in-flight runs, then closes the HTTP client and stops the lease. Ignores a 401 claim response after logging it once.
- **Technologies**: asyncio, httpx (via `InternalClient`).
- **Deployment**: Created by `loop.start()` in `main.py::serve`; module-level singleton `_loop` accessible via `loop.current()`.

### 3.3 LeaderLease (`src/rqark_task/leader.py`)

- **Description**: Elects a single claiming worker using a Redis key (`tasks:leader` by default). Acquires with `SET key owner NX EX ttl`; renews/releases with Lua scripts (`if redis.call('get', KEYS[1]) == ARGV[1] then ...`). Renewal interval is `max(TTL/3, 1.0)` seconds. Per-call timeout 10s. If Redis is unreachable, leadership is dropped and the worker stays idle instead of risking two leaders.
- **Technologies**: `redis.asyncio` (`redis[hiredis]`), Lua scripting.
- **Deployment**: Instantiated by `TaskLoop`; runs as a background asyncio task.

### 3.4 Runner (`src/rqark_task/runner.py`)

- **Description**:
  - `ClaimedRun.from_payload()` parses a claim payload (run_id, user_id, task id/name/prompt, session_id, actor_token, agent_def, provider_def).
  - `InternalClient` (httpx.AsyncClient, one lazily-created connection pool) does `POST {DATA_CLOUD_URL}/api/internal/tasks/claim` with `{"limit": n}` and `PATCH {DATA_CLOUD_URL}/api/internal/tasks/{task_id}/runs/{run_id}` with `{status, error, session_id}`; both send header `X-Internal-Token`.
  - `execute()` builds the agent/provider via `rqark-app` (`_build_agent`, `_build_provider`), creates `Workspace(run.user_id, image=SANDBOX_IMAGE)`, ensures the workspace within `WORKSPACE_START_TIMEOUT`, and when `WORKTREE_REPO` is set gives the run its own git worktree under `/workspace/.rqark/worktrees/<run_id>` (`_open_worktree`, within `WORKTREE_OPEN_TIMEOUT`) before `swap_agent(agent, workspace)` so `workspace.subdir` is the worktree. It builds a `RQArkDataCloudClient` with `api_key=run.actor_token`, creates `CloudStorage(..., source='TASK')` and `AgentApp`, obtains/creates the session, sets its title to `task_name`, and runs `app.chat(prompt, agent, session_id=...)` under `TASK_RUN_TIMEOUT`. The worktree is removed in `finally` (`_close_worktree`), keeping its branch and any dirty tree.
  - Status values: `ok`, `error` (with a reason such as `timeout`, `AGENT_NOT_FOUND`, `PROVIDER_NOT_FOUND`, `WORKSPACE_TIMEOUT`), `cancelled`.
  - Cleanup is shielded (`_run_to_completion` / `asyncio.shield`) so the finalize call still reaches the data cloud when the run is cancelled on shutdown; a second cancel leaves the cleanup task running in the background. On non-`ok` status the partial transcript (capped by `TASK_STREAM_MAX_CHARS`) is saved via `CloudStorage.save()`. The per-run data-cloud client is closed and `release_memory()` is called in `finally`.
  - `LocalStream` subscribes to `app.on_content()` and keeps a bounded transcript prefix.
  - `run_once(limit)` claims a batch and executes runs sequentially (used by `--once`).
- **Technologies**: `rqark-app` (AgentApp, RQArkDataCloudClient, CloudStorage), `rqark-core` (message/chunk types), `rqark-sandbox` (Workspace, swap_agent), httpx.
- **Deployment**: In-process, one asyncio task per claimed run (or sequential in `--once`).

### 3.5 Configuration (`src/rqark_task/config.py`)

- **Description**: Reads all settings from `os.environ` at import time. `REDIS_URL` wins over `REDIS_SERVER`/`REDIS_PORT`.
- **Technologies**: Python `os.getenv`.
- **Deployment**: Supplied via `.env`, compose `environment:` blocks, or the host environment.

### 3.6 Memory management (`src/rqark_task/memory.py`)

- **Description**: `freeze()` calls `gc.collect()` then `gc.freeze()` at startup so long-lived imported objects leave the collector scan set. `release_memory()` calls `gc.collect()` and, on Linux with glibc, `malloc_trim(0)` via ctypes to hand freed heap pages back to the kernel; returns whether pages were returned.
- **Technologies**: `gc`, `ctypes`, `platform`.
- **Deployment**: In-process, called after each run and before exiting `--once`.

### 3.7 Redis client (`src/rqark_task/redis.py`)

- **Description**: Builds one `ConnectionPool` from `REDIS_URL` (with `decode_responses=True`, `socket_connect_timeout=5`) and returns a `Redis` bound to it; returns `None` if the pool cannot be created.
- **Technologies**: `redis.asyncio`.
- **Deployment**: In-process; used only by `LeaderLease`.

### 3.8 Logging (`src/rqark_task/logging.py`)

- **Description**: `basicConfig` with level from `LOG_LEVEL` (default `INFO`), format `%(asctime)s %(levelname)s [%(name)s] %(message)s`.
- **Technologies**: Python `logging`.
- **Deployment**: In-process, called once from `main.py`.

## 4. Data Stores

- **Redis** - used only for the leader lease key `tasks:leader` (TTL `TASK_LEADER_TTL`, default 60s). Connection via `REDIS_URL` (default `redis://{REDIS_SERVER}:{REDIS_PORT}/0`). No other data is stored by this service.
- **Data cloud (`rqark-data-cloud`)** - the authoritative store for tasks, runs, sessions and transcripts. This service only reads claim payloads from it and writes finalize updates and (on failure) session transcripts through its HTTP API and `RQArkDataCloudClient` (sessions) and `CloudStorage` (transcripts).
- **Workspace containers (`rqark-sandbox`)** - per-run Docker containers named `rqark-user-<slug>-workspace` by `rqark-sandbox`, derived from the user id (sanitised, with a hash suffix when changed or a hash-only slug when nothing is left), using `SANDBOX_IMAGE` (default `ubuntu:24.04`). Their filesystem is created and managed by `rqark-sandbox`; the runner opens the workspace and never stops it.
- **No local database or file store** in this repository.

## 5. External Integrations / APIs

- **rqark-data-cloud** (`DATA_CLOUD_URL`, default `http://localhost:7302`):
  - `POST /api/internal/tasks/claim` - body `{"limit": n}`, returns `{"runs": [...]}`.
  - `PATCH /api/internal/tasks/{task_id}/runs/{run_id}` - body `{"status", "error", "session_id"}`.
  - Authentication: `X-Internal-Token: <INTERNAL_TOKEN>` header on both.
  - Also used through `RQArkDataCloudClient` (API key = the run's `actor_token`) for sessions, model proxying and transcript saving.
- **Redis** - leader election lease (see 3.3, 4).
- **Docker daemon** - accessed through the mounted `/var/run/docker.sock` so `rqark-sandbox` can start sibling workspace containers.
- **rqark-agent-cloud** - no direct integration; both services communicate only with `rqark-data-cloud`.
- **GitHub Container Registry (ghcr.io)** - image publish target from CI.

## 6. Deployment & Infrastructure

- **Cloud provider**: TBD (not stated in the repository). The production compose runs on a host that has Docker, an external `rqark-project` Docker network, and a reachable `server:7302` data cloud and `redis`.
- **Container image**: `docker/Dockerfile` based on the uv Python base image, installs `git`, `ca-certificates`, `curl`, syncs dependencies with `uv sync --frozen --no-dev`, copies `main.py`, `src/`, `docker/entrypoint.sh`, CMD `/app/docker/entrypoint.sh`.
- **Local compose** (`docker-compose.yml`): service `task`, build from `docker/Dockerfile`, mounts `/var/run/docker.sock`, `extra_hosts: host.docker.internal:host-gateway`, `env_file: .env`, sets `DATA_CLOUD_URL` from the `DATA_CLOUD_URL_DOCKER` override var (default `http://host.docker.internal:7302`) and `REDIS_SERVER` from the `REDIS_SERVER_DOCKER` override var (default `host.docker.internal`), `stop_grace_period: 90s`, `restart: unless-stopped`.
- **Production compose** (`docker-compose.production.yml`): service `task`, joins external network `rqark-project`, `DATA_CLOUD_URL=http://server:7302`, `REDIS_SERVER=redis`, `mem_limit` `${MEM_LIMIT:-2g}`, `stop_grace_period: 90s`, `restart: unless-stopped`, mounts docker socket, passes through `INTERNAL_TOKEN`, `TASK_*`, `SANDBOX_*`, `WORKSPACE_*`, `RQARK_MEMORY_AUTO_WRITE`.
- **Scheduling**: production is designed to be driven by a host cron timer:
  `*/15 * * * * cd /srv/rqark-task && docker compose -f docker-compose.production.yml run --rm task --once`.
  Pre-pulling the image is optional: on first use `rqark-sandbox` catches `ImageNotFound` and pulls it.
- **CI/CD**: `.github/workflows/release.yml` - on pushing a `v*` tag (and manual `workflow_dispatch` when ref is a tag): builds `linux/amd64` and `linux/arm64` via `docker/build-push-action`, pushes per-platform digests to `ghcr.io/<repo>`, then a `merge` job creates a manifest list tagged `X.Y.Z` and `X.Y` using `docker/metadata-action` semver tags. GitHub Actions cache `type=gha`.
- **Monitoring**: only structured-to-console logging via `logging` (stdout/stderr) with `LOG_LEVEL`. No metrics, tracing or alerting configured in this repository.

## 7. Security Considerations

- **Authentication**:
  - Worker -> data cloud internal endpoints: shared secret `INTERNAL_TOKEN` sent as `X-Internal-Token`. The loop stays idle while it is empty. A 401 is logged once and treated as a blocked claim.
  - Worker -> data cloud service APIs (sessions, model proxy, transcript storage): per-run `actor_token` used as the API key of `RQArkDataCloudClient` (a run token only reaches its own session).
- **Authorization**: Authorization decisions are made by `rqark-data-cloud`; this worker acts with the privileges granted to the internal token and the run's actor token. Single-claim enforcement relies on the Redis leader lease so only one worker claims at a time.
- **Data encryption**: TLS is not configured in this repository; the production compose points at plain `http://server:7302` and `redis`. Encryption in transit is TBD (depends on the deployment network); encryption at rest is handled by the data cloud / Redis (TBD).
- **Key security tools/practices**:
  - `INTERNAL_TOKEN` is read from the environment; `.env` in the repository tree is a local development file and is not excluded by `.gitignore`. Treat any token value placed there as a development secret and rotate it for any shared environment.
  - Workspace containers are created per run in `rqark-sandbox` using `SANDBOX_IMAGE`; the service mounts the host Docker socket, which grants the container Docker-daemon-level access to the host (inherent to the sibling-container design).
  - Run isolation: each run builds its own agent, data-cloud client and workspace, and closes/releases them when it finishes.
  - Memory/resource limits: `TASK_RUN_TIMEOUT` (600s), `TASK_STREAM_MAX_CHARS` (200000), `WORKSPACE_START_TIMEOUT` (30s), `WORKTREE_OPEN_TIMEOUT` (60s), `WORKTREE_CLOSE_TIMEOUT` (30s), `WORKSPACE_MAX_BYTES` (104857600), `WORKSPACE_SHELL_MAX_BYTES` (8388608), container `mem_limit` 2GB.
  - Worktree sweep: the leader runs `reaper.reap_all` in `tick()` at most once per `WORKTREE_SWEEP_SECONDS`, visiting only the users whose sandbox containers are running and removing worktrees untouched for `WORKTREE_MAX_AGE` seconds that have no uncommitted changes; dirty, recently touched and live worktrees are kept. `reaper.live_worktrees(user_id)` reads the `chat:worktree:<user_id>:<session_id>` marks the agent cloud refreshes for a session whose worktree is in use, and skips those names.
  - `.github/workflows` defines only the release image build; no SAST/dependency scanning workflow.
  - `RQARK_MEMORY_AUTO_WRITE` defaults to `0` because a run token cannot read account switches for memory writes.

## 8. Development & Testing Environment

- **Python**: `>=3.14` (`requires-python`, `.python-version` = 3.14).
- **Package manager**: `uv` (`uv.lock`, `uv sync`).
- **Local setup**:
  ```bash
  uv sync
  python main.py
  ```
  or `docker compose up -d --build`. Both require Redis and a reachable data cloud; `.env` points at localhost for both (`DATA_CLOUD_URL=http://localhost:7302`, `REDIS_SERVER=localhost`).
- **One-shot**:
  ```bash
  docker compose run --rm task --once --limit N
  ```
- **Testing**: `uv run pytest` (pytest with `pytest-asyncio`, `asyncio_mode = "auto"`, `testpaths = ["tests"]`). Tests use fakes (FakeRedis, FakeClient, FakeStorage, FakeWorkspace) and monkeypatch - no live Redis or data cloud required.
- **Code quality**:
  - `uv run ruff check --fix` (primary; ruff selects `E`, `F`, `I`, `N`, `W`, ignores `E501`, line-length 240, target py314, single quotes)
  - `uv run ty check --fix` (primary type check; tests excluded)
  - `uv run pyright` and `uv run mypy` (occasional, py3.14 targets)
  - Rule (AGENTS.md): no code comments in this repository; merge commits only, no squash/rebase merge, no `git revert`; PEP 758 `except A, B:` without parens is valid.
  - `.github/workflows` contains no test/lint workflow; checks are run locally per `CONTRIBUTING.md`.

## 9. Project Identification

- **Project Name**: rqark-task (Red Queen Ark Task)
- **Primary Contact/Team**: RedQueenArk (`authors = [{ name = "RedQueenArk" }]` in `pyproject.toml`)
- **License**: MIT (`LICENSE`)

## 10. Glossary / Acronyms

- **RQArk / Red Queen Ark**: the umbrella name for this ecosystem of AI agent services ("Red Queen" referencing the Resident Evil AI, "Ark" referencing the underground facility).
- **rqark-core**: stateless AI agent engine library (agent loop, tools, prompts, streaming events).
- **rqark-app**: stateful AI engine library on top of core (sessions, agents, providers).
- **rqark-sandbox**: Docker workspace library providing file, shell and git tools for an agent.
- **rqark-data-cloud**: accounts, stored data and HTTP API; the identity and data source of the ecosystem.
- **rqark-agent-cloud**: HTTP/WebSocket service over `rqark-app` (chat, ASR, voice); no direct interaction with this repo.
- **Data cloud**: shorthand for `rqark-data-cloud`.
- **Task / scheduled run / run**: a scheduled agent execution owned by the data cloud; this worker claims and executes individual runs identified by `run_id` and `task_id`.
- **Claim**: the `POST /api/internal/tasks/claim` call that atomically hands a run to this worker.
- **Finalize**: the `PATCH /api/internal/tasks/{task_id}/runs/{run_id}` call that reports a run's terminal status.
- **Leader lease**: the Redis key `tasks:leader` granting one worker permission to claim.
- **TTL**: time to live (seconds).
- **TASK_SOURCE**: constant `'TASK'` passed to `CloudStorage` as the source of saved sessions.
- **GHCR**: GitHub Container Registry.
- **CI/CD**: continuous integration / continuous delivery.
