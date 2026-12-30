import asyncio
import base64
import hashlib
import json
import time
from collections.abc import AsyncIterator
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError
from subnet_common.competition.match_report import DuelWinner
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.subscription import SubscriptionBusy, subscription
from witness_client import WitnessError

from judge_service.judges.astra import AstraJudge
from judge_service.settings import Settings


def _response(
    vote: str,
    *,
    model: str = "gpt-6.3-astra",
    effort: str = "high",
    status: str = "completed",
    inputs: int = 515,
    outputs: int = 49,
) -> httpx.Response:
    event = {
        "type": f"response.{status}",
        "response": {
            "model": model,
            "reasoning": {"effort": effort},
            "status": status,
            "usage": {"input_tokens": inputs, "output_tokens": outputs},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": vote}]}],
        },
    }
    return httpx.Response(200, content=f"data: {json.dumps(event)}\n\n")


@pytest.mark.parametrize(
    "ab, ba, winner",
    [
        ("L", "R", DuelWinner.LEFT),
        ("R", "L", DuelWinner.RIGHT),
        ("L", "L", DuelWinner.DRAW),
        ("R", "R", DuelWinner.DRAW),
        ("L", "D", DuelWinner.DRAW),
        ("R", "D", DuelWinner.DRAW),
        ("D", "L", DuelWinner.DRAW),
        ("D", "R", DuelWinner.DRAW),
        ("D", "D", DuelWinner.DRAW),
    ],
)
async def test_two_independent_subscription_votes(settings: Settings, ab: str, ba: str, winner: DuelWinner) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        with pytest.raises(SubscriptionBusy), subscription(settings.codex_home):
            pytest.fail("Judge released the login during inference")
        return _response("01 " + ab) if len(requests) == 1 else _response("01 " + ba, inputs=514, outputs=77)

    with patch(
        "judge_service.judges.astra.subscription_credentials", side_effect=[("first", "a"), ("next", "a")]
    ) as login:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            result, detail = await AstraJudge(http, settings, GracefulShutdown()).compare(b"ab", b"ba")

    assert result == winner
    assert detail == {
        "model": "gpt-6.3-astra",
        "effort": "high",
        "ab": ab,
        "ba": ba,
        "usage": {
            "ab": {"input_tokens": 515, "output_tokens": 49},
            "ba": {"input_tokens": 514, "output_tokens": 77},
        },
    }
    login.assert_called_with(settings.codex_home, "codex")
    for request, image, token in zip(requests, [b"ab", b"ba"], ["first", "next"], strict=True):
        assert request.method == "POST"
        assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert request.headers["ChatGPT-Account-Id"] == "a"
        assert request.headers["Accept"] == "text/event-stream"
        body = json.loads(request.content)
        (message,) = body.pop("input")
        assert message["role"] == "user"
        picture, prompt = message["content"]
        assert picture == {
            "type": "input_image",
            "image_url": "data:image/png;base64," + base64.b64encode(image).decode(),
            "detail": "high",
        }
        assert prompt["type"] == "input_text"
        assert hashlib.sha256(prompt["text"].encode()).hexdigest() == (
            "6dc778deb9ed1aadc3e5c608be6fecb81d130cabcb783f2a1f432290c47c18b0"
        )
        assert body == {
            "model": "gpt-6.3-astra",
            "reasoning": {"effort": "high"},
            "service_tier": "default",
            "instructions": "",
            "stream": True,
            "store": False,
            "tools": [],
        }


@pytest.mark.parametrize(
    "second, error",
    [
        (_response("02 L"), ValueError),
        (_response("01 L\n01 D"), ValueError),
        (_response("01 R", model="other"), ValueError),
        (_response("01 R", effort="low"), ValueError),
        (_response("01 R", status="incomplete"), WitnessError),
        (httpx.Response(200, content=b"data: [DONE]\n\n"), ValueError),
        (_response("01 R", inputs=0), ValueError),
        (_response("01 R", outputs=0), ValueError),
        (httpx.Response(429), SubscriptionBusy),
    ],
)
async def test_invalid_second_vote_fails_the_duel(
    settings: Settings, second: httpx.Response, error: type[Exception]
) -> None:
    replies = iter([_response("01 D"), second])
    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))) as http:
            with pytest.raises(error):
                await AstraJudge(http, settings, GracefulShutdown()).compare(b"ab", b"ba")


@pytest.mark.parametrize(
    "reason,delay",
    [("retry", 600), ("reset", 720), ("primary", 600), ("secondary", 600), ("stream", 120), ("invalid", 120)],
)
async def test_exhaustion_defers_both_orders_across_restart(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, reason: str, delay: int
) -> None:
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    calls = 0

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls > 1:
            return _response("01 R")
        if reason == "retry":
            return httpx.Response(429, headers={"Retry-After": "600"})
        if reason == "invalid":
            return httpx.Response(429, headers={"Retry-After": "unknown"})
        if reason == "reset":
            return httpx.Response(429, json={"error": {"resets_at": now + 600, "resets_in_seconds": 720}})
        if reason == "stream":
            return httpx.Response(200, text='data: {"type":"error","code":"usage_limit_reached"}\n\n')
        response = _response("01 L")
        response.headers[f"x-codex-{reason}-used-percent"] = "100"
        response.headers[f"x-codex-{reason}-reset-after-seconds"] = "600"
        return response

    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")) as login:
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            with pytest.raises(SubscriptionBusy):
                await AstraJudge(http, settings, GracefulShutdown()).compare(b"ab", b"ba")
            now += delay - 1
            restarted = AstraJudge(http, settings, GracefulShutdown())
            with pytest.raises(SubscriptionBusy):
                await restarted.compare(b"ab", b"ba")
            assert calls == login.call_count == 1
            now += 2
            await restarted.compare(b"ab", b"ba")
            assert calls == 3


async def test_cancellation_releases_login_after_inference_stops(settings: Settings) -> None:
    started = asyncio.Event()
    finished = asyncio.Event()

    async def serve(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
            return _response("01 L")
        finally:
            finished.set()

    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            judge = AstraJudge(http, settings, GracefulShutdown())
            task = asyncio.create_task(judge.compare(b"ab", b"ba"))
            await asyncio.wait_for(started.wait(), 2)
            with pytest.raises(SubscriptionBusy), subscription(settings.codex_home):
                pytest.fail("Login released while request was active")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with subscription(settings.codex_home):
                assert finished.is_set()


@pytest.mark.parametrize("first_delay,second_delay", [(600, 1200), (1200, 600)])
async def test_parallel_limit_drains_inflight_requests_and_preserves_latest_reset(
    settings: Settings, first_delay: int, second_delay: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subnet_common.competition.state import CompetitionState, RoundStage

    from judge_service.discord import NULL_DISCORD_NOTIFIER
    from judge_service.judge_iteration import judge_iteration
    from tests import test_round_runner_scenario as scenario

    prompts = [f"p{i}" for i in range(9)]
    generations = {p: {"js": "https://cdn/x.js", "views": "https://cdn/x"} for p in prompts}
    monkeypatch.setattr(scenario, "PROMPTS", [f"{p}.png" for p in prompts])
    monkeypatch.setattr(scenario, "_GENERATIONS_JSON", json.dumps(generations))
    git = scenario._world([scenario.HK_A])
    git.files["state.json"] = CompetitionState(current_round=1, stage=RoundStage.DUELS).model_dump_json()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    limited = asyncio.Event()
    calls = finished = 0

    async def serve(request: httpx.Request) -> httpx.Response:
        nonlocal calls, finished
        calls += 1
        if calls == 8:
            limited.set()
            return httpx.Response(429, headers={"Retry-After": str(first_delay)})
        await asyncio.wait_for(limited.wait(), 2)
        with pytest.raises(SubscriptionBusy), subscription(settings.codex_home, maintenance=True):
            pytest.fail("Login released while another request was active")
        finished += 1
        response = _response("01 L")
        if finished == 7:
            response.headers["x-codex-primary-used-percent"] = "100"
            response.headers["x-codex-primary-reset-after-seconds"] = str(second_delay)
        return response

    shutdown = GracefulShutdown()
    with (
        patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")),
        patch("judge_service.match_execution.load_sheets", return_value=(b"ab", b"ba")),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            judge = AstraJudge(http, settings, shutdown)
            with pytest.raises(SubscriptionBusy):
                await judge_iteration(git, judge, settings, shutdown, NULL_DISCORD_NOTIFIER)
    assert calls == 8 and finished == 7 and not git.committed
    now += 1199
    with pytest.raises(SubscriptionBusy), subscription(settings.codex_home):
        pytest.fail("Shorter limit replaced the longer one")
    now += 2
    with subscription(settings.codex_home):
        pass


async def test_shutdown_after_first_order_releases_login_without_sending_second(settings: Settings) -> None:
    shutdown = GracefulShutdown()

    def serve(request: httpx.Request) -> httpx.Response:
        shutdown.request_shutdown()
        return _response("01 L")

    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")) as login:
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            with pytest.raises(asyncio.CancelledError):
                await AstraJudge(http, settings, shutdown).compare(b"ab", b"ba")
    with subscription(settings.codex_home):
        login.assert_called_once()


def test_judge_rejects_more_than_eight_concurrent_calls(settings: Settings) -> None:
    with pytest.raises(ValidationError, match="MAX_CONCURRENT_VLM_CALLS"):
        Settings(
            GITHUB_REPO=settings.github_repo,
            GITHUB_TOKEN=settings.github_token,
            LEADER_CODEX_HOME=settings.codex_home,
            MAX_CONCURRENT_VLM_CALLS=9,
        )


@pytest.mark.parametrize("status", [429, 200])
async def test_quota_headers_stop_votes_before_body_finishes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    reading = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            reading.set()
            await release.wait()
            yield b'{"error":{"resets_in_seconds":900}}' if status == 429 else _response("01 L").content

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls > 1:
            return _response("01 R")
        headers = (
            {"Content-Type": "application/json", "Retry-After": "600"}
            if status == 429
            else {"x-codex-primary-used-percent": "100", "x-codex-primary-reset-after-seconds": "600"}
        )
        return httpx.Response(status, headers=headers, stream=SlowBody())

    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            judge = AstraJudge(http, settings, GracefulShutdown())
            first = asyncio.create_task(judge.compare(b"ab", b"ba"))
            await asyncio.wait_for(reading.wait(), 2)
            try:
                with pytest.raises(SubscriptionBusy):
                    await judge.compare(b"second", b"swapped")
                assert float((settings.codex_home / "subscription.retry").read_text()) == now + 600
            finally:
                release.set()
                with pytest.raises(SubscriptionBusy):
                    await first
    assert calls == 1
    assert float((settings.codex_home / "subscription.retry").read_text()) == now + (900 if status == 429 else 600)


async def test_cooldown_expiry_during_drain_does_not_start_reverse_vote(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    limited = asyncio.Event()
    calls = 0

    async def serve(request: httpx.Request) -> httpx.Response:
        nonlocal calls, now
        calls += 1
        if calls == 1:
            await asyncio.wait_for(limited.wait(), 2)
            now += settings.min_check_state_interval_seconds + 1
        elif calls == 2:
            limited.set()
            return httpx.Response(429)
        return _response("01 R")

    with patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
            judge = AstraJudge(http, settings, GracefulShutdown())
            results = await asyncio.gather(judge.compare(b"a", b"b"), judge.compare(b"c", b"d"), return_exceptions=True)
            assert calls == 2
            assert all(isinstance(result, SubscriptionBusy) for result in results)
            await AstraJudge(http, settings, GracefulShutdown()).compare(b"a", b"b")
            assert calls == 4


@pytest.mark.parametrize("failure", ["503", "invalid"])
async def test_failed_vote_after_limit_still_saves_late_verdict_and_longer_reset(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from subnet_common.competition.generations import GenerationResult

    from judge_service.checkpoint import MatchCheckpoint
    from judge_service.match_execution import run_match

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    shutdown = GracefulShutdown()
    gens = {key: GenerationResult(js="file.js", views="renders") for key in ("a", "b", "c")}
    inflight = asyncio.Event()
    limited = asyncio.Event()
    failed = asyncio.Event()
    reverse_votes = 0

    async def serve(request: httpx.Request) -> httpx.Response:
        nonlocal reverse_votes
        image = json.loads(request.content)["input"][0]["content"][0]["image_url"]
        if base64.b64decode(image.split(",")[1]) == b"ab":
            return _response("01 L")
        reverse_votes += 1
        if reverse_votes == 1:
            await inflight.wait()
            limited.set()
            return httpx.Response(429, headers={"Retry-After": "600"})
        if reverse_votes == 2:
            await limited.wait()
            failed.set()
            return httpx.Response(503) if failure == "503" else _response("invalid")
        inflight.set()
        await failed.wait()
        await asyncio.sleep(0)
        response = _response("01 R")
        response.headers.update(
            {"x-codex-secondary-used-percent": "100", "x-codex-secondary-reset-after-seconds": "1800"}
        )
        return response

    def checkpoint() -> MatchCheckpoint:
        return MatchCheckpoint(settings, 1, "left", "right", "rev")

    with (
        patch("judge_service.judges.astra.subscription_credentials", return_value=("test", "a")),
        patch("judge_service.match_execution.load_sheets", return_value=(b"ab", b"ba")),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http, asyncio.timeout(3):
            judge = AstraJudge(http, settings, shutdown)
            with pytest.raises(SubscriptionBusy):
                await run_match(
                    judge, checkpoint(), ["a.png", "b.png", "c.png"], gens, gens, "left", "right", 3, shutdown
                )

    saved = checkpoint()
    verdict = saved.get(saved.duel_key("c.png", gens["c"], gens["c"]))
    assert verdict and verdict.winner == DuelWinner.LEFT
    assert float((settings.codex_home / "subscription.retry").read_text()) == now + 1800
