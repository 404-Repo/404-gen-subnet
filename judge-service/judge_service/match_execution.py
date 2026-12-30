import asyncio

import httpx
from loguru import logger
from subnet_common.competition.generations import GenerationResult
from subnet_common.competition.match_report import DuelReport, DuelWinner, MatchReport
from subnet_common.competition.prompts import prompt_ids
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.subscription import SubscriptionBusy

from judge_service.checkpoint import MatchCheckpoint
from judge_service.judges.astra import AstraJudge
from judge_service.judges.sheets import load_sheets


WINNER_TO_SCORE: dict[DuelWinner, int] = {
    DuelWinner.RIGHT: 1,
    DuelWinner.LEFT: -1,
    DuelWinner.DRAW: 0,
    DuelWinner.SKIPPED: 0,
}


async def run_match(
    judge: AstraJudge,
    checkpoint: MatchCheckpoint,
    prompts: list[str],
    left_gens: dict[str, GenerationResult],
    right_gens: dict[str, GenerationResult],
    left: str,
    right: str,
    max_concurrent_vlm_calls: int,
    shutdown: GracefulShutdown,
) -> MatchReport:
    """Each worker judges one prompt at a time, with its two requests in sequence."""
    match_label = f"{left[:10]} vs {right[:10]}"
    match_start = asyncio.get_running_loop().time()
    logger.info(f"match {match_label}: starting {len(prompts)} duels (vlm_call_cap={max_concurrent_vlm_calls})")

    duels: list[DuelReport] = []
    pending = zip(prompt_ids(prompts), prompts, strict=True)

    deferred: SubscriptionBusy | None = None

    async def worker() -> None:
        nonlocal deferred
        for stem, prompt in pending:
            if deferred is not None:
                return
            left_gen = left_gens.get(stem, GenerationResult())
            right_gen = right_gens.get(stem, GenerationResult())
            key = checkpoint.duel_key(prompt, left_gen, right_gen)
            saved = checkpoint.get(key)
            if saved is not None:
                duels.append(saved)
                continue
            try:
                duel = await _evaluate_prompt(
                    judge=judge,
                    http=http,
                    stem=stem,
                    prompt=prompt,
                    left_gen=left_gen,
                    right_gen=right_gen,
                    shutdown=shutdown,
                )
                checkpoint.record(key, duel)
            except SubscriptionBusy as error:
                deferred = error
                return
            except Exception:
                if deferred is None and not judge.rate_limited:
                    raise
                # During a cooldown, other workers may still deliver verdicts or a later reset.
                logger.exception(f"{stem} / {match_label}: duel failed while draining requests")
                deferred = SubscriptionBusy("Subscription limit reached while draining requests")
                return
            duels.append(duel)
            logger.info(f"{stem} / {match_label}: winner={duel.winner.value}")

    async with (
        httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), follow_redirects=True, trust_env=False) as http,
        asyncio.TaskGroup() as group,
    ):
        for _ in range(min(max_concurrent_vlm_calls, len(prompts))):
            group.create_task(worker())

    if deferred is not None:
        raise deferred

    if not shutdown.should_stop and len(duels) != len(prompts):
        raise RuntimeError("Match interrupted before every duel completed")

    duels.sort(key=lambda d: d.name)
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


async def _evaluate_prompt(
    judge: AstraJudge,
    http: httpx.AsyncClient,
    stem: str,
    prompt: str,
    left_gen: GenerationResult,
    right_gen: GenerationResult,
    shutdown: GracefulShutdown,
) -> DuelReport:
    left, right = left_gen.views, right_gen.views
    duel = DuelReport(
        name=stem,
        prompt=prompt,
        left_js=left_gen.js,
        left_png=f"{left}/grid.png" if left else None,
        right_js=right_gen.js,
        right_png=f"{right}/grid.png" if right else None,
    )

    if shutdown.should_stop:
        return duel
    if not left and not right:
        duel.winner, duel.detail = DuelWinner.DRAW, {"reason": "no previews on either side"}
    elif not left:
        duel.winner, duel.detail = DuelWinner.RIGHT, {"reason": "no preview from left"}
    elif not right:
        duel.winner, duel.detail = DuelWinner.LEFT, {"reason": "no preview from right"}
    else:
        ab, ba = await load_sheets(http, prompt, left, right)
        if not shutdown.should_stop:
            duel.winner, duel.detail = await judge.compare(ab, ba)
    return duel
