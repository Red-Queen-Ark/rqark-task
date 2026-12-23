import asyncio
import logging

from rqark_sandbox.workspace import Workspace
from rqark_sandbox.worktree import reap_worktrees, running_sandbox_users

from rqark_task.config import SANDBOX_IMAGE, WORKTREE_MAX_AGE, WORKTREE_REPO
from rqark_task.redis import get_redis

logger = logging.getLogger(__name__)

WORKTREE_KEY_PREFIX = 'chat:worktree:'


async def live_worktrees(user_id: str) -> set[str]:
    """Session names whose worktrees are marked in use for this user.

    The agent cloud refreshes a key per live session worktree; a name found
    here is a session's own checkout, which the sweep skips while the mark is
    fresh.
    """
    redis = await get_redis()
    if redis is None:
        return set()
    prefix = f'{WORKTREE_KEY_PREFIX}{user_id}:'
    names: set[str] = set()
    try:
        async for key in redis.scan_iter(match=f'{prefix}*'):
            name = key[len(prefix) :]
            if name:
                names.add(name)
    except Exception:
        logger.warning('cannot read live worktrees user=%s', user_id, exc_info=True)
    return names


async def reap_all(max_age: float = WORKTREE_MAX_AGE, repo: str = WORKTREE_REPO, users: list[str] | None = None) -> int:
    """Removes stale worktrees from the sandboxes that are running right now.

    Returns the number of worktrees removed. A user whose sandbox is not running
    is skipped rather than woken up; worktrees there wait for the next run. A
    session worktree marked live by the agent cloud is kept.
    """
    if not repo:
        return 0
    targets = users if users is not None else await asyncio.to_thread(running_sandbox_users)
    removed_total = 0
    for user_id in targets:
        workspace = Workspace(user_id, image=SANDBOX_IMAGE)
        try:
            skip = await live_worktrees(user_id)
            removed, kept = await reap_worktrees(workspace, repo, max_age, skip=skip)
        except Exception:
            logger.exception('worktree sweep failed user=%s', user_id)
            continue
        if removed or kept:
            logger.info('worktree sweep user=%s removed=%d kept=%d', user_id, len(removed), len(kept))
        removed_total += len(removed)
    return removed_total
