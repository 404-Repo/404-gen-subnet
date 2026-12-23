import json
from collections.abc import Iterator
from functools import partial
from unittest.mock import AsyncMock, Mock, call, patch

import httpx
import pytest
from openai import APIError
from pod_gateway.runpod import PodProvider, ProviderUnavailable
from pydantic import SecretStr
from subnet_common.competition.match_report import DuelWinner
from subnet_common.competition.state import CompetitionState, RoundStage
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.testing import MockGitHubClient
from subnet_common.witness.models import Pod

import main
from judge_service.discord import NULL_DISCORD_NOTIFIER
from judge_service.judge_iteration import run_judge_iteration
from judge_service.judges.multi_stage import MODEL
from judge_service.settings import Settings
from tests.test_round_runner_scenario import HK_A, _deliver_passes, _winner, _world


POD = Pod("pod123", "judge-94bafc07fa280ac6-r1", "vllm", "RUNNING", {})


@pytest.fixture
def git() -> MockGitHubClient:
    git = _world([HK_A])
    git.files["state.json"] = CompetitionState(current_round=1, stage=RoundStage.DUELS).model_dump_json()
    return git


@pytest.fixture
def provider() -> Mock:
    provider = Mock(spec=PodProvider)
    provider.list.return_value = []
    provider.create.return_value = POD
    provider.get.return_value = None
    return provider


@pytest.fixture
def vllm() -> AsyncMock:
    return AsyncMock(return_value=httpx.Response(200, json={"data": [{"id": MODEL}]}))


@pytest.fixture
def managed(git: MockGitHubClient, provider: Mock, vllm: AsyncMock) -> Iterator[Settings]:
    with (
        patch("judge_service.judge_iteration.GitHubClient") as github,
        patch("judge_service.judge_iteration.RunPodClient", return_value=provider),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", vllm),
    ):
        github.return_value.__aenter__.return_value = git
        yield Settings(
            _env_file=None,
            GITHUB_REPO="test/repo",
            GITHUB_BRANCH="main",
            GITHUB_TOKEN=SecretStr("test-token"),
            RUNPOD_PROVIDER_API_KEY="test-provider",
            JUDGE_POD_TEMPLATE_ID="test-template",
            JUDGE_GPU_ID="NVIDIA L40S",
            JUDGE_POD_API_KEY="test-model",
            PAUSE_ON_STAGE_END=False,
            DISCORD_WEBHOOK_URL=None,
        )


async def test_one_pod_until_verified_winner_is_saved(managed: Settings, git: MockGitHubClient, provider: Mock) -> None:
    shutdown = GracefulShutdown()

    def verify(timeout: float) -> None:
        provider.delete.assert_not_called()
        _deliver_passes(git, HK_A)

    def delete(pod_id: str) -> None:
        assert _winner(git) == HK_A
        assert CompetitionState.model_validate_json(git.committed["state.json"]).stage == RoundStage.FINALIZING

    provider.delete.side_effect = delete
    with (
        patch.object(shutdown, "wait", side_effect=verify),
        patch("judge_service.match_execution.evaluate_duel", return_value=(DuelWinner.RIGHT, {})) as score,
    ):
        await run_judge_iteration(managed, shutdown, NULL_DISCORD_NOTIFIER)

    provider.create.assert_called_once_with(
        {
            "name": POD.name,
            "templateId": "test-template",
            "gpu": {"id": "NVIDIA L40S", "count": 1},
            "ports": ["8000/http"],
        }
    )
    assert str(score.await_args.kwargs["vlm"].base_url) == "https://pod123-8000.proxy.runpod.net/v1/"
    provider.delete.assert_called_once_with(POD.id)


async def test_restart_reuses_pod_and_retries_only_its_cleanup(
    managed: Settings, git: MockGitHubClient, provider: Mock
) -> None:
    managed.pause_on_stage_end = True
    provider.list.return_value = [POD, Pod("other", "judge-eeeeeeeeeeeeeeee-r1", "vllm", "RUNNING", {})]
    provider.get.side_effect = [POD, None]

    with (
        patch("judge_service.match_execution.evaluate_duel", return_value=(DuelWinner.DRAW, {})),
        pytest.raises(ProviderUnavailable, match="unconfirmed"),
    ):
        await run_judge_iteration(managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER)

    assert CompetitionState.model_validate_json(git.committed["state.json"]).stage == RoundStage.PAUSED
    await run_judge_iteration(managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER)
    provider.create.assert_not_called()
    assert provider.delete.call_args_list == [call(POD.id), call(POD.id)]


async def test_failed_finalization_keeps_pod(managed: Settings, git: MockGitHubClient, provider: Mock) -> None:
    git.files["rounds/1/matches_matrix.csv"] = f"left,right,margin\nleader,{HK_A},0.0"
    provider.list.return_value = [POD]
    with (
        patch.object(git, "commit_files", side_effect=RuntimeError("Branch advanced")) as commit,
        pytest.raises(RuntimeError, match="Branch advanced"),
    ):
        await run_judge_iteration(managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER)
    commit.assert_awaited_once()
    assert commit.await_args.kwargs["base_sha"] == git.ref_sha
    assert set(commit.await_args.kwargs["files"]) == {"rounds/1/winner.json", "state.json"}
    provider.delete.assert_not_called()


async def test_disjoint_views_resolve_without_a_gpu(managed: Settings, git: MockGitHubClient, provider: Mock) -> None:
    for hotkey, missing in [("leader", "p0"), (HK_A, "p1")]:
        path = f"rounds/1/{hotkey}/generated.json"
        generations = json.loads(git.files[path])
        generations[missing] = {"failure_reason": "generation failed"}
        git.files[path] = json.dumps(generations)
    await run_judge_iteration(managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER)
    report = json.loads(git.committed[f"rounds/1/{HK_A}/duels_leader.json"])
    assert [duel["winner"] for duel in report["duels"]] == ["right", "left"]
    provider.create.assert_not_called()


async def test_pause_during_startup_releases_pod_before_scoring(
    managed: Settings, git: MockGitHubClient, provider: Mock, vllm: AsyncMock
) -> None:
    shutdown = GracefulShutdown()
    vllm.side_effect = [httpx.Response(200, json={"data": [{"id": "wrong-model"}]}), vllm.return_value]

    def pause(timeout: float) -> None:
        git.files["state.json"] = CompetitionState(current_round=1, stage=RoundStage.PAUSED).model_dump_json()

    with (
        patch.object(shutdown, "wait", side_effect=pause),
        patch("judge_service.match_execution.evaluate_duel", return_value=(DuelWinner.DRAW, {})) as score,
    ):
        await run_judge_iteration(managed, shutdown, NULL_DISCORD_NOTIFIER)
    score.assert_not_awaited()
    assert not git.committed
    provider.delete.assert_called_once_with(POD.id)


async def test_startup_timeout_releases_pod(managed: Settings, provider: Mock, vllm: AsyncMock) -> None:
    vllm.return_value = httpx.Response(503)
    shutdown = GracefulShutdown()
    with patch.object(shutdown, "wait", side_effect=TimeoutError), pytest.raises(ProviderUnavailable):
        await run_judge_iteration(managed, shutdown, NULL_DISCORD_NOTIFIER)
    provider.delete.assert_called_once_with(POD.id)


def _scoring_error(status: int, request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": MODEL}]})
    return httpx.Response(status, json={"error": {"message": "Unavailable"}}, headers={"x-should-retry": "false"})


@pytest.mark.parametrize("status", [503, 200])
async def test_backend_error_leaves_match_unscored(
    managed: Settings, git: MockGitHubClient, vllm: AsyncMock, status: int
) -> None:
    vllm.side_effect = partial(_scoring_error, status)
    with pytest.raises(APIError):
        await run_judge_iteration(managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER)
    assert not git.committed


@pytest.mark.parametrize("status", [400, 422])
async def test_rejected_scoring_retries_cleanup_then_waits_for_restart(
    managed: Settings, git: MockGitHubClient, provider: Mock, vllm: AsyncMock, status: int
) -> None:
    vllm.side_effect = partial(_scoring_error, status)
    provider.get.side_effect = [ProviderUnavailable("Offline"), None]
    shutdown = Mock(spec=GracefulShutdown, should_stop=False)

    def wait(timeout: float | None = None) -> bool:
        if timeout is not None:
            provider.delete.assert_called_once_with(POD.id)
        return timeout is None

    shutdown.wait.side_effect = wait
    with (
        patch.object(main, "Settings", return_value=managed),
        patch.object(main, "setup_logging"),
        patch.object(main, "GracefulShutdown", return_value=shutdown),
    ):
        await main.main()
    shutdown.wait.assert_awaited_with()
    assert provider.delete.call_args_list == [call(POD.id), call(POD.id)]
    provider.create.assert_called_once()
    assert not git.committed
