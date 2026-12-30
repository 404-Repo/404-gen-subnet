from datetime import datetime

import httpx
from loguru import logger
from subnet_common.competition.state import RoundStage, require_state
from subnet_common.git_batcher import GitBatcher
from subnet_common.github import GitHubClient
from subnet_common.graceful_shutdown import GracefulShutdown

from judge_service.discord import DiscordNotifier
from judge_service.judges.astra import AstraJudge
from judge_service.round_runner import RoundRunner
from judge_service.settings import Settings


async def run_judge_iteration(
    settings: Settings, shutdown: GracefulShutdown, discord: DiscordNotifier
) -> datetime | None:
    """Entry point: creates I/O dependencies and delegates to judge_iteration."""
    async with (
        GitHubClient(repo=settings.github_repo, token=settings.github_token.get_secret_value()) as git,
        httpx.AsyncClient(timeout=settings.openai_timeout_seconds, trust_env=False, follow_redirects=False) as http,
    ):
        return await judge_iteration(
            git=git,
            judge=AstraJudge(http, settings, shutdown),
            settings=settings,
            shutdown=shutdown,
            discord=discord,
        )


async def judge_iteration(
    git: GitHubClient,
    judge: AstraJudge,
    settings: Settings,
    shutdown: GracefulShutdown,
    discord: DiscordNotifier,
) -> datetime | None:
    """Run one judge cycle.

    Loads state from Git, delegates to RoundRunner if in Duels stage,
    and persists results. Stops early if the round winner is verified.

    Returns the current state's `next_stage_eta` (when the round transitions out of the
    current stage) so the caller can schedule the next wake-up.
    """
    ref = await git.get_ref_sha(ref=settings.github_branch)
    state = await require_state(git, ref=ref)
    logger.info(f"Commit: {ref[:10]}, state: {state}")

    if state.stage != RoundStage.DUELS:
        return state.next_stage_eta

    git_batcher = await GitBatcher.create(git=git, branch=settings.github_branch, base_sha=ref)
    runner = await RoundRunner.create(
        git_batcher=git_batcher,
        state=state,
        judge=judge,
        settings=settings,
        discord=discord,
    )
    await runner.run(shutdown)
    return state.next_stage_eta
