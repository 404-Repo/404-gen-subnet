import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from loguru import logger
from openai import APIError, AsyncOpenAI
from subnet_common.competition.generations import GenerationResult
from subnet_common.competition.match_report import DuelReport, DuelWinner, MatchReport
from subnet_common.graceful_shutdown import GracefulShutdown

from judge_service.judges.multi_stage import evaluate_duel


GetOpenAI = Callable[[], Awaitable[AsyncOpenAI]]

WINNER_TO_SCORE: dict[DuelWinner, int] = {
    DuelWinner.RIGHT: 1,
    DuelWinner.LEFT: -1,
    DuelWinner.DRAW: 0,
    DuelWinner.SKIPPED: 0,
}


async def run_match(
    get_openai: GetOpenAI,
    prompts: list[str],
    seed: int,
    left_gens: dict[str, GenerationResult],
    right_gens: dict[str, GenerationResult],
    left: str,
    right: str,
    max_concurrent_vlm_calls: int,
    shutdown: GracefulShutdown,
) -> MatchReport:
    """Run all prompt duels for a match between two miners using the multi-stage judge.

    Duels run strictly one at a time so each duel's reference image and view PNGs stay
    resident in vLLM's prefix cache for its whole pipeline, instead of being evicted by
    sibling duels' prefixes. Within a duel the stages still fan out their VLM calls,
    bounded by `max_concurrent_vlm_calls`.
    """
    sem = asyncio.Semaphore(max_concurrent_vlm_calls)
    match_label = f"{left[:10]} vs {right[:10]}"
    match_start = asyncio.get_running_loop().time()
    logger.info(f"match {match_label}: starting {len(prompts)} duels (vlm_call_cap={max_concurrent_vlm_calls})")

    duels: list[DuelReport] = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as http:
        for prompt in prompts:
            duels.append(
                await _evaluate_prompt(
                    get_openai=get_openai,
                    http=http,
                    sem=sem,
                    prompt=prompt,
                    left_gen=left_gens.get(Path(prompt).stem, GenerationResult()),
                    right_gen=right_gens.get(Path(prompt).stem, GenerationResult()),
                    seed=seed,
                    shutdown=shutdown,
                    log_id=f"{Path(prompt).stem} / {match_label}",
                )
            )
    duels = sorted(duels, key=lambda d: d.name)

    score = sum(WINNER_TO_SCORE[d.winner] for d in duels)
    margin = score / len(duels) if duels else 0
    elapsed = asyncio.get_running_loop().time() - match_start
    logger.info(f"match {match_label}: done in {elapsed:.1f}s, score={score:+d}, margin={margin:+.2%}")
    return MatchReport(
        left=left,
        right=right,
        score=score,
        margin=margin,
        duels=duels,
    )


def _preview_url(gen: GenerationResult) -> str | None:
    """Grid PNG for the duel report — 4 views at a glance is more useful than just front."""
    if not gen.views:
        return None
    return f"{gen.views}/grid.png"


async def _evaluate_prompt(
    get_openai: GetOpenAI,
    http: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    prompt: str,
    left_gen: GenerationResult,
    right_gen: GenerationResult,
    seed: int,
    shutdown: GracefulShutdown,
    log_id: str = "",
) -> DuelReport:
    """Run one prompt duel. Skips with SKIPPED if shutdown fires before evaluation starts."""
    stem = Path(prompt).stem
    left_url = _preview_url(left_gen)
    right_url = _preview_url(right_gen)

    duel = DuelReport(
        name=stem,
        prompt=prompt,
        left_js=left_gen.js,
        left_png=left_url,
        right_js=right_gen.js,
        right_png=right_url,
        winner=DuelWinner.SKIPPED,
    )

    if shutdown.should_stop:
        return duel
    if not left_gen.views or not right_gen.views:
        if left_gen.views:
            duel.winner = DuelWinner.LEFT
            duel.detail = {"reason": "no preview from right"}
        elif right_gen.views:
            duel.winner = DuelWinner.RIGHT
            duel.detail = {"reason": "no preview from left"}
        else:
            duel.winner = DuelWinner.DRAW
            duel.detail = {"reason": "no previews on either side"}
        return duel

    openai = await get_openai()
    try:
        winner, detail = await evaluate_duel(
            vlm=openai,
            http=http,
            sem=sem,
            prompt_url=prompt,
            left_views=left_gen.views,
            right_views=right_gen.views,
            seed=seed,
            log_id=log_id or stem,
        )
        duel.winner = winner
        duel.detail = detail
    except APIError:
        raise
    except Exception as e:
        logger.exception(f"duel evaluation failed for {stem}: {e}")
    return duel
