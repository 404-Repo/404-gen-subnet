from contextlib import AsyncExitStack
from datetime import datetime

import httpx
from loguru import logger
from openai import AsyncOpenAI, AuthenticationError, BadRequestError, PermissionDeniedError, UnprocessableEntityError
from pod_gateway.runpod import PodProvider, RunPodClient
from subnet_common.competition.state import RoundStage, require_state
from subnet_common.git_batcher import GitBatcher
from subnet_common.github import GitHubClient
from subnet_common.graceful_shutdown import GracefulShutdown

from judge_service.discord import DiscordNotifier
from judge_service.judge_pod import JudgePod, WrongJudgeModel
from judge_service.round_runner import RoundRunner
from judge_service.settings import Settings


CONFIGURATION_ERRORS = (
    AuthenticationError,
    PermissionDeniedError,
    BadRequestError,
    UnprocessableEntityError,
    WrongJudgeModel,
)


class _RoundChanged(Exception):
    """The round left DUELS while vLLM was starting."""


async def run_judge_iteration(
    settings: Settings, shutdown: GracefulShutdown, discord: DiscordNotifier
) -> datetime | None:
    """Entry point: creates I/O dependencies and delegates to judge_iteration."""
    async with (
        GitHubClient(repo=settings.github_repo, token=settings.github_token.get_secret_value()) as git,
        _create_openai_client(settings) as openai,
        AsyncExitStack() as stack,
    ):
        provider = None
        if settings.runpod_api_key is not None:
            http = stack.enter_context(RunPodClient.http_client())
            provider = RunPodClient(settings.runpod_api_key.get_secret_value(), http)
        return await judge_iteration(
            git=git, openai=openai, settings=settings, shutdown=shutdown, discord=discord, provider=provider
        )


async def judge_iteration(
    git: GitHubClient,
    openai: AsyncOpenAI,
    settings: Settings,
    shutdown: GracefulShutdown,
    discord: DiscordNotifier,
    provider: PodProvider | None = None,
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

    pod = JudgePod(provider, settings, state.current_round) if provider is not None else None
    if state.stage != RoundStage.DUELS:
        if pod is not None:
            await pod.terminate()
        return state.next_stage_eta

    async def get_openai() -> AsyncOpenAI:
        if pod is not None and not pod.active:
            await pod.ensure_ready(openai, shutdown)
            current = await require_state(git, ref=settings.github_branch)
            if current.current_round != state.current_round or current.stage != RoundStage.DUELS:
                raise _RoundChanged
        return openai

    git_batcher = await GitBatcher.create(git=git, branch=settings.github_branch, base_sha=ref)
    runner = await RoundRunner.create(
        git_batcher=git_batcher,
        state=state,
        get_openai=get_openai,
        settings=settings,
        discord=discord,
    )
    try:
        left_duels = await runner.run(shutdown, on_idle=pod.cleanup_previous if pod else None)
    except _RoundChanged:
        logger.info("Leaving round {} after an external state change during Pod startup", state.current_round)
        left_duels = True
    except CONFIGURATION_ERRORS as exc:
        if isinstance(exc, (BadRequestError, UnprocessableEntityError)):
            error = RuntimeError(
                f"vLLM rejected a scoring request (HTTP {exc.status_code}). "
                "Check the inputs and model settings, then restart the judge."
            )
        elif isinstance(exc, WrongJudgeModel):
            error = exc
        else:
            error = RuntimeError("vLLM rejected the judge credentials. Correct the key and restart the judge.")
        logger.error(str(error))
        await discord.notify_cycle_error(error)
        if pod is not None:
            await pod.terminate_before_restart(shutdown)
        raise
    if pod is not None and left_duels:
        await pod.terminate()
    return state.next_stage_eta


def _create_openai_client(settings: Settings) -> AsyncOpenAI:
    key = settings.pod_api_key or settings.openai_api_key
    if key is None:
        raise ValueError("Missing vLLM API key")
    # max_connections sized to comfortably exceed `max_concurrent_vlm_calls` so the sem is
    # the bottleneck, never the HTTP pool. Keepalive is generous since vLLM benefits from
    # warm prefix-cache hits across requests.
    return AsyncOpenAI(
        base_url=settings.openai_base_url,
        api_key=key.get_secret_value(),
        timeout=settings.openai_timeout_seconds,
        http_client=httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=64, max_connections=128)),
    )
