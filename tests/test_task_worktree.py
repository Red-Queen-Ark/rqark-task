import asyncio

import pytest
from rqark_app.cloud.client import RQArkDataCloudClient
from rqark_sandbox.worktree import WorktreeError

from rqark_task import runner as runner_module
from rqark_task.runner import ClaimedRun, execute

RUN_ID = 'run-1'
USER_ID = 'user-1'
TASK_ID = 'task-1'
SESSION_ID = 'session-1'
REPO = 'repos/me/project'
SUBDIR = '.rqark/worktrees/run-1'

PAYLOAD = {
    'run_id': RUN_ID,
    'user_id': USER_ID,
    'task': {'id': TASK_ID, 'name': 'Morning brief', 'prompt': 'Summarise my inbox.', 'agent_name': 'assistant', 'provider_name': 'openai'},
    'agent_def': {'id': 'agent-1', 'name': 'assistant', 'description': '', 'prompts': [], 'tools': []},
    'provider_def': {'id': 'provider-1', 'name': 'openai', 'model_name': 'gpt-5', 'api_key': 'sk-test', 'api_base': 'https://example.com', 'priority': 1, 'combine': False},
    'session_id': SESSION_ID,
    'actor_token': 'run-token',
}


class FakeClient:
    def __init__(self):
        self.finalized = []

    async def finalize(self, task_id, run_id, status, error='', session_id=None):
        self.finalized.append((task_id, run_id, status, error, session_id))


class FakeWorkspace:
    instances: list['FakeWorkspace'] = []

    def __init__(self, user_id, image=''):
        self.user_id = user_id
        self.image = image
        self.subdir = ''
        self.ensured = False
        self.ensure_delay = 0
        FakeWorkspace.instances.append(self)

    async def ensure(self):
        self.ensured = True
        if self.ensure_delay:
            await asyncio.sleep(self.ensure_delay)


class FakeAgent:
    name = 'assistant'
    prompts: list = []
    tools: list = []


class FakeProvider:
    name = 'openai'


class FakeSessionManager:
    async def get_or_create(self, session_id):
        return runner_module.Session(uuid=session_id)

    async def save(self, session):
        return None


class FakeApp:
    def __init__(self, *args, **kwargs):
        self.provider_mgr = type('Manager', (), {'switch_to': lambda self, index: None})()
        self.session_mgr = FakeSessionManager()

    def on_content(self):
        return lambda fn: fn

    async def chat(self, *args, **kwargs):
        return None


class FakeStorage:
    source = 'TASK'

    def __init__(self, *args, **kwargs):
        pass

    async def save(self, session):
        return None


class SpyClient(RQArkDataCloudClient):
    instances: list['SpyClient'] = []

    def __init__(self, *args, **kwargs):
        self.closed = False
        SpyClient.instances.append(self)

    async def aclose(self):
        self.closed = True


@pytest.fixture
def sandbox(monkeypatch):
    FakeWorkspace.instances = []
    SpyClient.instances = []
    monkeypatch.setattr(runner_module, 'WORKTREE_REPO', REPO)
    monkeypatch.setattr(runner_module, 'Workspace', FakeWorkspace)
    monkeypatch.setattr(runner_module, 'RQArkDataCloudClient', SpyClient)
    monkeypatch.setattr(runner_module, '_build_agent', lambda info: FakeAgent())
    monkeypatch.setattr(runner_module, '_build_provider', lambda info: FakeProvider())
    monkeypatch.setattr(runner_module, 'AgentApp', FakeApp)
    monkeypatch.setattr(runner_module, 'CloudStorage', FakeStorage)
    yield
    FakeWorkspace.instances = []


async def test_a_run_works_in_its_own_worktree(sandbox, monkeypatch):
    opened: list[str] = []
    closed: list[str] = []

    async def open_worktree(workspace, run):
        opened.append(run.run_id)
        workspace.subdir = SUBDIR

    async def close_worktree(workspace, run):
        closed.append(run.run_id)

    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    monkeypatch.setattr(runner_module, '_close_worktree', close_worktree)

    await execute(FakeClient(), ClaimedRun.from_payload(PAYLOAD))

    assert opened == [RUN_ID]
    assert closed == [RUN_ID]


async def test_the_worktree_is_set_after_the_workspace_opens(sandbox, monkeypatch):
    order: list[str] = []

    async def ensure(workspace):
        order.append('ensure')

    async def open_worktree(workspace, run):
        order.append('worktree')
        workspace.subdir = SUBDIR

    async def close_worktree(workspace, run):
        return None

    monkeypatch.setattr(FakeWorkspace, 'ensure', ensure)
    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    monkeypatch.setattr(runner_module, '_close_worktree', close_worktree)

    await execute(FakeClient(), ClaimedRun.from_payload(PAYLOAD))

    assert order == ['ensure', 'worktree']
    assert FakeWorkspace.instances[0].subdir == SUBDIR


async def test_a_worktree_that_cannot_be_added_fails_the_run(sandbox, monkeypatch):
    async def broken_worktree(workspace, run):
        raise WorktreeError('not a git repository')

    monkeypatch.setattr(runner_module, '_open_worktree', broken_worktree)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert client.finalized == [(TASK_ID, RUN_ID, 'error', 'WORKTREE_FAILED', SESSION_ID)]
    assert SpyClient.instances[0].closed is True


async def test_a_run_without_a_worktree_repo_never_touches_the_worktree(sandbox, monkeypatch):
    monkeypatch.setattr(runner_module, 'WORKTREE_REPO', '')

    async def never(workspace, repo, name):
        raise AssertionError('no worktree should be created')

    monkeypatch.setattr(runner_module, 'ensure_worktree', never)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert client.finalized == [(TASK_ID, RUN_ID, 'ok', '', SESSION_ID)]
    assert FakeWorkspace.instances[0].subdir == ''


async def test_a_worktree_removal_that_fails_leaves_the_run_ok(sandbox, monkeypatch):
    removed: list[str] = []

    async def open_worktree(workspace, run):
        workspace.subdir = SUBDIR

    async def failing_remove(workspace, repo, name):
        removed.append(name)
        raise RuntimeError('the worktree has local modifications')

    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    monkeypatch.setattr(runner_module, 'remove_worktree', failing_remove)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert removed == [RUN_ID]
    assert client.finalized == [(TASK_ID, RUN_ID, 'ok', '', SESSION_ID)]


async def test_a_repository_that_is_missing_leaves_the_run_at_the_root(sandbox, monkeypatch):
    workspace = FakeWorkspace(USER_ID)

    async def no_repository(workspace, repo, name):
        return None

    monkeypatch.setattr(runner_module, 'ensure_worktree', no_repository)

    await runner_module._open_worktree(workspace, ClaimedRun.from_payload(PAYLOAD))

    assert workspace.subdir == ''


async def test_a_workspace_that_never_starts_never_opens_a_worktree(sandbox, monkeypatch):
    async def slow_ensure(workspace):
        await asyncio.sleep(30)

    monkeypatch.setattr(FakeWorkspace, 'ensure', slow_ensure)
    monkeypatch.setattr(runner_module, 'WORKSPACE_START_TIMEOUT', 0.05)
    touched: list[str] = []

    async def open_worktree(workspace, run):
        touched.append('open')

    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert touched == []
    assert client.finalized == [(TASK_ID, RUN_ID, 'error', 'WORKSPACE_TIMEOUT', SESSION_ID)]


async def test_a_worktree_that_takes_too_long_is_removed_and_fails_the_run(sandbox, monkeypatch):
    removed: list[str] = []

    async def slow_open(workspace, run):
        await asyncio.sleep(30)

    async def record_remove(workspace, run):
        if workspace is None:
            return
        removed.append(run.run_id)

    monkeypatch.setattr(runner_module, '_open_worktree', slow_open)
    monkeypatch.setattr(runner_module, '_close_worktree', record_remove)
    monkeypatch.setattr(runner_module, 'WORKTREE_OPEN_TIMEOUT', 0.05)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert removed == [RUN_ID]
    assert client.finalized == [(TASK_ID, RUN_ID, 'error', 'WORKTREE_FAILED', SESSION_ID)]


async def test_a_worktree_that_got_opened_is_abandoned_when_swap_agent_fails(sandbox, monkeypatch):
    closed: list[str] = []

    async def open_worktree(workspace, run):
        workspace.subdir = SUBDIR

    async def record_close(workspace, run):
        if workspace is None:
            return
        closed.append(run.run_id)

    def broken_swap(agent, workspace):
        raise RuntimeError('swap failed')

    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    monkeypatch.setattr(runner_module, '_close_worktree', record_close)
    monkeypatch.setattr(runner_module, 'swap_agent', broken_swap)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert closed == [RUN_ID]
    assert all(item.closed for item in SpyClient.instances)
    assert client.finalized == [(TASK_ID, RUN_ID, 'error', 'swap failed', SESSION_ID)]


async def test_a_worktree_that_got_opened_is_removed_when_the_run_fails(sandbox, monkeypatch):
    closed: list[str] = []

    async def open_worktree(workspace, run):
        workspace.subdir = SUBDIR

    async def record_close(workspace, run):
        if workspace is None:
            return
        closed.append(run.run_id)

    async def broken_chat(self, *args, **kwargs):
        raise RuntimeError('the model is gone')

    monkeypatch.setattr(runner_module, '_open_worktree', open_worktree)
    monkeypatch.setattr(runner_module, '_close_worktree', record_close)
    monkeypatch.setattr(FakeApp, 'chat', broken_chat)
    client = FakeClient()

    await execute(client, ClaimedRun.from_payload(PAYLOAD))

    assert closed == [RUN_ID]
    assert client.finalized == [(TASK_ID, RUN_ID, 'error', 'the model is gone', SESSION_ID)]


async def test_the_worktree_follows_its_run_name(sandbox, monkeypatch):
    names: list[tuple[str, str, str]] = []

    async def record(workspace, repo, name):
        names.append((workspace.user_id, repo, name))
        return SUBDIR

    monkeypatch.setattr(runner_module, 'ensure_worktree', record)
    workspace = FakeWorkspace(USER_ID)

    await runner_module._open_worktree(workspace, ClaimedRun.from_payload(PAYLOAD))

    assert names == [(USER_ID, REPO, RUN_ID)]
    assert workspace.subdir == SUBDIR
