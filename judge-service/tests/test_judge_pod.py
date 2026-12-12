import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from openai import AsyncOpenAI
from pod_gateway.runpod import PodProvider, ProviderUnavailable, RunPodClient
from pydantic import SecretStr, ValidationError
from subnet_common.competition.match_report import MatchReport
from subnet_common.competition.state import CompetitionState, RoundStage
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.testing import MockGitHubClient
from subnet_common.witness.models import Pod

from judge_service.discord import NULL_DISCORD_NOTIFIER
from judge_service.judge_iteration import judge_iteration, run_judge_iteration
from judge_service.judges.multi_stage import MODEL
from judge_service.settings import Settings
from tests.test_round_runner_scenario import HK_A, HK_B, _deliver_passes, _world


POD = Pod("pod123", "judge-94bafc07fa280ac6-r1", "vllm", "RUNNING", {})


@pytest.fixture
def managed() -> Settings:
    return Settings(
        GITHUB_REPO="test/repo",
        GITHUB_BRANCH="main",
        GITHUB_TOKEN=SecretStr("test-token"),
        RUNPOD_PROVIDER_API_KEY="test-provider",
        JUDGE_POD_TEMPLATE_ID="test-template",
        JUDGE_GPU_ID="NVIDIA L40S",
        JUDGE_POD_API_KEY="test-model",
        OPENAI_API_KEY="test-fixed",
    )


def _duels(miners: list[str]) -> MockGitHubClient:
    git = _world(miners)
    git.files["state.json"] = CompetitionState(current_round=1, stage=RoundStage.DUELS).model_dump_json()
    return git


@pytest.mark.parametrize("pause", [False, True])
async def test_one_pod_until_round_commit(managed: Settings, pause: bool) -> None:
    managed.pause_on_stage_end = pause
    git = _duels([HK_A, HK_B])
    shutdown = GracefulShutdown()
    events: list[str] = []

    def runpod(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-provider"
        match request.method, request.url.path:
            case "GET", "/v2/pods":
                return httpx.Response(200, json={"pods": [], "pagination": {"hasNextPage": False}})
            case "POST", "/v2/pods":
                assert json.loads(request.content) == {
                    "name": POD.name,
                    "templateId": "test-template",
                    "gpu": {"id": "NVIDIA L40S", "count": 1},
                    "ports": ["8000/http"],
                }
                events.append("create")
                return httpx.Response(
                    201, json={"id": POD.id, "name": POD.name, "image": POD.image, "status": "PROVISIONING"}
                )
            case "DELETE", "/v2/pods/pod123":
                assert "rounds/1/winner.json" in git.committed
                stage = CompetitionState.model_validate_json(git.committed["state.json"]).stage
                assert stage == (RoundStage.PAUSED if pause else RoundStage.FINALIZING)
                events.append("delete")
                return httpx.Response(204)
            case "GET", "/v2/pods/pod123":
                events.append("confirm")
                return httpx.Response(404)
            case _:
                pytest.fail(f"Unexpected RunPod request {request}")

    def models(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://pod123-8000.proxy.runpod.net/v1/models"
        assert request.headers["Authorization"] == "Bearer test-model"
        if "cold" not in events:
            events.append("cold")
            return httpx.Response(502)
        if "starting" not in events:
            events.append("starting")
            return httpx.Response(200, text="starting")
        if "loading" not in events:
            events.append("loading")
            return httpx.Response(200, json={"data": [{"id": "another-model"}]})
        events.append("ready")
        return httpx.Response(200, json={"data": [{"id": MODEL}]})

    async def score(*, openai: AsyncOpenAI, left: str, right: str, **kwargs: object) -> MatchReport:
        assert str(openai.base_url) == "https://pod123-8000.proxy.runpod.net/v1/"
        assert "ready" in events
        events.append("match")
        return MatchReport(left=left, right=right, score=1, margin=1 if right == HK_A else 0, duels=[])

    async def wait(timeout: float) -> bool:
        if "match" in events:
            assert "delete" not in events
            events.append("verify")
            _deliver_passes(git, HK_A)
        return False

    with (
        patch("judge_service.judge_iteration.GitHubClient") as github,
        patch.object(RunPodClient, "http_client", return_value=httpx.Client(transport=httpx.MockTransport(runpod))),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=models),
        patch("judge_service.round_runner.run_match", side_effect=score),
        patch.object(shutdown, "wait", side_effect=wait),
    ):
        github.return_value.__aenter__.return_value = git
        await run_judge_iteration(managed, shutdown, NULL_DISCORD_NOTIFIER)

    assert events.count("create") == 1
    assert events.count("match") == 2
    assert events[-3:] == ["verify", "delete", "confirm"]


@pytest.fixture
def provider() -> Mock:
    provider = Mock(spec=PodProvider)
    provider.list.return_value = [POD]
    provider.get.return_value = None
    return provider


async def test_restart_reuses_pod_and_retries_unconfirmed_cleanup(managed: Settings, provider: Mock) -> None:
    git = _duels([HK_A])
    provider.get.side_effect = [POD, None]
    other = Pod("other", "judge-eeeeeeeeeeeeeeee-r1", "vllm", "RUNNING", {})
    provider.list.return_value = [POD, other]
    report = MatchReport(left="leader", right=HK_A, score=0, margin=0, duels=[])
    with (
        patch("judge_service.round_runner.run_match", return_value=report) as score,
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            return_value=httpx.Response(200, json={"data": [{"id": MODEL}]}),
        ),
    ):
        async with AsyncOpenAI(api_key="test-model") as client:
            with pytest.raises(ProviderUnavailable, match="unconfirmed"):
                await judge_iteration(git, client, managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
            assert "rounds/1/winner.json" in git.committed
            git.files["state.json"] = CompetitionState(current_round=2, stage=RoundStage.OPEN).model_dump_json()
            await judge_iteration(git, client, managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)

    score.assert_awaited_once()
    provider.create.assert_not_called()
    assert [call.args for call in provider.delete.call_args_list] == [(POD.id,), (POD.id,)]


async def test_commit_failure_keeps_pod_for_duels(managed: Settings, provider: Mock) -> None:
    git = _duels([])
    discord = AsyncMock()
    with (
        patch.object(git, "commit_files", side_effect=RuntimeError("Git offline")),
        pytest.raises(RuntimeError, match="commit finalization"),
    ):
        await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), discord, provider)
    assert CompetitionState.model_validate_json(git.files["state.json"]).stage == RoundStage.DUELS
    discord.notify_round_finalized.assert_not_awaited()
    provider.delete.assert_not_called()


@pytest.mark.parametrize("miners", [[], [HK_A]])
async def test_no_gpu_with_no_submissions_or_missing_baseline(
    managed: Settings, provider: Mock, miners: list[str]
) -> None:
    git = _duels(miners)
    del git.files["rounds/1/leader/generated.json"]
    provider.list.return_value = []
    await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    provider.create.assert_not_called()
    assert ("rounds/1/winner.json" in git.committed) == (not miners)


async def test_readiness_timeout_releases_pod_without_scoring(managed: Settings, provider: Mock) -> None:
    managed.pod_startup_timeout_seconds = 1
    git = _duels([HK_A])
    with (
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", return_value=httpx.Response(503)),
        patch("judge_service.round_runner.run_match") as score,
        pytest.raises(ProviderUnavailable, match="timed out"),
    ):
        async with AsyncOpenAI(api_key="test-model") as client:
            await judge_iteration(git, client, managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    score.assert_not_awaited()
    provider.delete.assert_called_once_with(POD.id)
    assert not git.committed


def test_incomplete_pod_settings_do_not_use_fixed_endpoint() -> None:
    with pytest.raises(ValidationError, match="JUDGE_GPU_ID"):
        Settings(
            GITHUB_REPO="test/repo",
            GITHUB_TOKEN=SecretStr("test"),
            OPENAI_API_KEY="test",
            JUDGE_POD_TEMPLATE_ID="example",
            JUDGE_GPU_ID=None,
        )
