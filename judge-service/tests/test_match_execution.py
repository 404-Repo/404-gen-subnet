import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from subnet_common.competition.generations import GenerationResult
from subnet_common.competition.match_report import DuelWinner, MatchReport
from subnet_common.graceful_shutdown import GracefulShutdown

from judge_service.checkpoint import MatchCheckpoint
from judge_service.match_execution import run_match
from judge_service.settings import Settings


def _gen(views: str | None = "https://cdn/preview") -> GenerationResult:
    return GenerationResult(js="https://cdn/model.js", views=views)


def _winners(report: MatchReport) -> dict[str, DuelWinner]:
    return {d.name: d.winner for d in report.duels}


async def _run(
    settings: Settings,
    judge: AsyncMock,
    prompts: list[str],
    left_gens: dict[str, GenerationResult],
    right_gens: dict[str, GenerationResult],
    shutdown: GracefulShutdown | None = None,
) -> MatchReport:
    with patch("judge_service.match_execution.load_sheets", return_value=(b"ab", b"ba")):
        return await run_match(
            judge=judge,
            checkpoint=MatchCheckpoint(settings, 1, "left_hk", "right_hk", "ref"),
            prompts=prompts,
            left_gens=left_gens,
            right_gens=right_gens,
            left="left_hk",
            right="right_hk",
            max_concurrent_vlm_calls=2,
            shutdown=shutdown or GracefulShutdown(),
        )


async def test_run_match_aggregates_scores_into_margin(settings: Settings) -> None:
    judge = AsyncMock()
    judge.compare.side_effect = [
        (DuelWinner.LEFT, {}),
        (DuelWinner.DRAW, {}),
        (DuelWinner.RIGHT, {}),
        (DuelWinner.RIGHT, {}),
    ]
    gens = {s: _gen() for s in "abcd"}
    report = await _run(settings, judge, ["a.png", "b.png", "c.png", "d.png"], left_gens=gens, right_gens=gens)

    assert _winners(report) == {
        "a": DuelWinner.LEFT,
        "b": DuelWinner.DRAW,
        "c": DuelWinner.RIGHT,
        "d": DuelWinner.RIGHT,
    }
    assert report.score == 1
    assert report.margin == 0.25


@pytest.mark.parametrize(
    "left_views, right_views, expected_winner",
    [
        (None, "https://cdn/p", DuelWinner.RIGHT),
        ("https://cdn/p", None, DuelWinner.LEFT),
        (None, None, DuelWinner.DRAW),
    ],
)
async def test_run_match_missing_preview_auto_resolves(
    settings: Settings, left_views: str | None, right_views: str | None, expected_winner: DuelWinner
) -> None:
    judge = AsyncMock()
    left_gens = {"table": _gen(views=left_views)}
    right_gens = {"table": _gen(views=right_views)}
    report = await _run(settings, judge, ["table.png"], left_gens, right_gens)
    assert _winners(report) == {"table": expected_winner}
    judge.compare.assert_not_called()


async def test_run_match_shutdown_skips_pending_duels(settings: Settings) -> None:
    shutdown = GracefulShutdown()
    shutdown.request_shutdown()
    judge = AsyncMock()
    gens = {"chair": _gen(), "table": _gen()}
    report = await _run(settings, judge, ["chair.png", "table.png"], gens, gens, shutdown)
    assert _winners(report) == {"chair": DuelWinner.SKIPPED, "table": DuelWinner.SKIPPED}
    judge.compare.assert_not_called()


async def test_run_match_persists_detail(settings: Settings) -> None:
    judge = AsyncMock()
    detail = {"model": "gpt-6.3-astra", "effort": "high", "ab": "R", "ba": "L"}
    judge.compare.return_value = (DuelWinner.RIGHT, detail)
    gens = {"chair-large": _gen()}
    report = await _run(settings, judge, ["https://images/chair%2Dlarge.png?token=a.b"], gens, gens)
    judge.compare.assert_awaited_once_with(b"ab", b"ba")
    assert report.duels[0].name == "chair-large"
    assert report.duels[0].winner == DuelWinner.RIGHT
    assert report.duels[0].detail == detail
    assert report.duels[0].left_png == "https://cdn/preview/grid.png"


async def test_run_match_bounds_parallel_calls_and_sorts_results(settings: Settings) -> None:
    active = peak = 0

    async def compare(ab: bytes, ba: bytes) -> tuple[DuelWinner, dict]:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return DuelWinner.LEFT, {}

    judge = AsyncMock()
    judge.compare.side_effect = compare
    gens = {s: _gen() for s in "dcba"}
    report = await _run(settings, judge, [f"{s}.png" for s in gens], gens, gens)
    assert peak == 2
    assert [duel.name for duel in report.duels] == list("abcd")
