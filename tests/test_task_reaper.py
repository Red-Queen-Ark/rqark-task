
import pytest

from rqark_task import loop as loop_module
from rqark_task import reaper as reaper_module
from rqark_task.loop import TaskLoop


class FakeWorkspace:
    instances: list['FakeWorkspace'] = []

    def __init__(self, user_id, image=''):
        self.user_id = user_id
        self.image = image
        FakeWorkspace.instances.append(self)


@pytest.fixture
def clean(monkeypatch):
    FakeWorkspace.instances = []
    monkeypatch.setattr(reaper_module, 'Workspace', FakeWorkspace)
    monkeypatch.setattr(reaper_module, 'SANDBOX_IMAGE', 'image:tag')

    async def no_live(user_id):
        return set()

    monkeypatch.setattr(reaper_module, 'live_worktrees', no_live)
    yield
    FakeWorkspace.instances = []


async def test_a_reap_visits_the_users_that_are_running(clean, monkeypatch):
    visited: list[tuple[str, str, float]] = []

    async def fake_reap(workspace, repo, max_age, **kwargs):
        visited.append((workspace.user_id, repo, max_age))
        return ['run-1'], []

    monkeypatch.setattr(reaper_module, 'reap_worktrees', fake_reap)

    removed = await reaper_module.reap_all(max_age=60, repo='repos/me/project', users=['u1', 'u2'])

    assert removed == 2
    assert visited == [('u1', 'repos/me/project', 60), ('u2', 'repos/me/project', 60)]


async def test_no_repository_means_no_sweep(clean, monkeypatch):
    async def never(workspace, repo, max_age, **kwargs):
        raise AssertionError('no sweep should run')

    monkeypatch.setattr(reaper_module, 'reap_worktrees', never)

    assert await reaper_module.reap_all(max_age=60, repo='', users=['u1']) == 0
    assert FakeWorkspace.instances == []


async def test_a_user_whose_sweep_crashes_does_not_stop_the_next(clean, monkeypatch):
    visited: list[str] = []

    async def fake_reap(workspace, repo, max_age, **kwargs):
        visited.append(workspace.user_id)
        if workspace.user_id == 'u1':
            raise RuntimeError('runtime exploded')
        return [], ['run-2']

    monkeypatch.setattr(reaper_module, 'reap_worktrees', fake_reap)

    assert await reaper_module.reap_all(max_age=60, repo='repos/me/project', users=['u1', 'u2']) == 0
    assert visited == ['u1', 'u2']


async def test_the_reaper_uses_the_running_sandboxes_when_no_users_are_given(clean, monkeypatch):
    monkeypatch.setattr(reaper_module, 'running_sandbox_users', lambda: ['u9'])

    async def fake_reap(workspace, repo, max_age, **kwargs):
        return ['run-1'], []

    monkeypatch.setattr(reaper_module, 'reap_worktrees', fake_reap)

    assert await reaper_module.reap_all(max_age=60, repo='repos/me/project') == 1
    assert [workspace.user_id for workspace in FakeWorkspace.instances] == ['u9']


class Leader:
    is_leader = True

    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        return None

    async def stop(self):
        return None


class NotLeader(Leader):
    is_leader = False


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(loop_module, 'INTERNAL_TOKEN', 'test-token')
    monkeypatch.setattr(loop_module, 'DATA_CLOUD_URL', 'http://data-cloud:7302')


async def test_the_loop_sweeps_the_leader_at_most_once_per_interval(monkeypatch):
    sweeps: list[int] = []

    async def sweep():
        sweeps.append(1)

    loop = TaskLoop(client=object(), concurrency=1, tick_seconds=60, sweep_seconds=3600, reaper=sweep, lease=Leader())
    monkeypatch.setattr(loop, 'free_slots', lambda: 0)

    await loop.tick()
    await loop.tick()

    assert sweeps == [1]


async def test_a_non_leader_never_sweeps(monkeypatch):
    sweeps: list[int] = []

    async def sweep():
        sweeps.append(1)

    loop = TaskLoop(client=object(), concurrency=1, tick_seconds=60, sweep_seconds=0, reaper=sweep, lease=NotLeader())
    monkeypatch.setattr(loop, 'free_slots', lambda: 0)

    await loop.tick()

    assert sweeps == []


async def test_a_crashed_sweep_does_not_stop_the_tick(monkeypatch):
    called: list[int] = []

    async def broken():
        called.append(1)
        raise RuntimeError('sweep exploded')

    loop = TaskLoop(client=object(), concurrency=1, tick_seconds=60, sweep_seconds=0, reaper=broken, lease=Leader())
    monkeypatch.setattr(loop, 'free_slots', lambda: 0)

    assert await loop.tick() == 0
    assert called == [1]


async def test_the_sweep_can_be_turned_off(monkeypatch):
    async def never():
        raise AssertionError('sweep is off')

    loop = TaskLoop(client=object(), concurrency=1, tick_seconds=60, sweep_seconds=-1, reaper=never, lease=Leader())
    monkeypatch.setattr(loop, 'free_slots', lambda: 0)

    assert await loop.tick() == 0


async def test_a_zero_interval_sweeps_on_every_tick(monkeypatch):
    sweeps: list[int] = []

    async def sweep():
        sweeps.append(1)

    loop = TaskLoop(client=object(), concurrency=1, tick_seconds=60, sweep_seconds=0, reaper=sweep, lease=Leader())
    monkeypatch.setattr(loop, 'free_slots', lambda: 0)

    await loop.tick()
    await loop.tick()

    assert sweeps == [1, 1]


async def test_a_live_session_worktree_is_skipped(clean, monkeypatch):
    seen: list[set[str]] = []

    async def live(user_id):
        return {'session-1'} if user_id == 'u1' else set()

    async def fake_reap(workspace, repo, max_age, skip=()):
        seen.append(set(skip))
        return [], ['session-1'] if skip else []

    monkeypatch.setattr(reaper_module, 'live_worktrees', live)
    monkeypatch.setattr(reaper_module, 'reap_worktrees', fake_reap)

    await reaper_module.reap_all(max_age=60, repo='repos/me/project', users=['u1', 'u2'])

    assert seen == [{'session-1'}, set()]


class FakeRedis:
    def __init__(self, keys):
        self.keys = list(keys)

    async def scan_iter(self, match):
        assert match == 'chat:worktree:u1:*'
        for key in self.keys:
            yield key


async def test_live_worktrees_reads_the_marks_of_one_user(monkeypatch):
    redis = FakeRedis(['chat:worktree:u1:s1', 'chat:worktree:u1:s2'])
    monkeypatch.setattr(reaper_module, 'get_redis', lambda: _returns(redis))

    assert await reaper_module.live_worktrees('u1') == {'s1', 's2'}


async def test_no_redis_means_no_live_worktrees(monkeypatch):
    monkeypatch.setattr(reaper_module, 'get_redis', lambda: _returns(None))

    assert await reaper_module.live_worktrees('u1') == set()


def _returns(value):
    async def inner():
        return value

    return inner()
