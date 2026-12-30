"""The local controllers coordinate even when they observe different round stages."""

import json
from pathlib import Path

import httpx
import pytest
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.subscription import SubscriptionBusy

from leader_generation_service.generation_iteration import generation_iteration


async def test_generation_and_judging_exclude_each_other_and_share_resets(scenario, settings, monkeypatch, clock):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "judge-service"))
    from judge_service.judges.astra import AstraJudge
    from judge_service.settings import Settings

    config = Settings(
        _env_file=None,
        GITHUB_REPO=settings.github_repo,
        GITHUB_TOKEN=settings.github_token,
        LEADER_CODEX_HOME=settings.codex_home,
    )
    calls = []

    async def serve(request):
        calls.append(request)
        with pytest.raises(SubscriptionBusy):
            await generation_iteration(scenario.controller, settings)
        assert scenario.deps.runner.started == [1]
        return httpx.Response(429, headers={"Retry-After": "2400"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        judge = AstraJudge(http, config, GracefulShutdown())
        await generation_iteration(scenario.controller, settings)
        with pytest.raises(SubscriptionBusy):
            await judge.compare(b"ab", b"ba")
        assert not calls
        await scenario.controller.stop()

        credentials = await scenario.deps.credentials.current()
        (settings.codex_home / "auth.json").write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {"access_token": credentials.access_token, "account_id": credentials.account_id},
                }
            )
        )
        with pytest.raises(SubscriptionBusy):
            await judge.compare(b"ab", b"ba")
        assert len(calls) == 1

    clock[0] += 1200
    with pytest.raises(SubscriptionBusy):
        await generation_iteration(scenario.controller, settings)
    clock[0] += 1201
    await generation_iteration(scenario.controller, settings)
    assert scenario.deps.runner.started == [1, 1]
