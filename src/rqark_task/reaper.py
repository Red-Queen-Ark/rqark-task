import asyncio
import logging

from rqark_sandbox.workspace import Workspace
from rqark_sandbox.worktree import reap_worktrees, running_sandbox_users

from rqark_task.config import SANDBOX_IMAGE, WORKTREE_MAX_AGE, WORKTREE_REPO

logger = logging.getLogger(__name__)


async def reap_all(max_age: float = WORKTREE_MAX_AGE, repo: str = WORKTREE_REPO, users: list[str] | None = None) -> int:
    """Removes stale worktrees from the sandboxes that are running right now.

    Returns the number of worktrees removed. A user whose sandbox is not running
    is skipped rather than woken up; worktrees there wait for the next run.
    """
    if not repo:
        return 0
    targets = users if users is not None else await asyncio.to_thread(running_sandbox_users)
    removed_total = 0
    for user_id in targets:
        workspace = Workspace(user_id, image=SANDBOX_IMAGE)
        try:
            removed, kept = await reap_worktrees(workspace, repo, max_age)
        except Exception:
            logger.exception('worktree sweep failed user=%s', user_id)
            continue
        if removed or kept:
            logger.info('worktree sweep user=%s removed=%d kept=%d', user_id, len(removed), len(kept))
        removed_total += len(removed)
    return removed_total
