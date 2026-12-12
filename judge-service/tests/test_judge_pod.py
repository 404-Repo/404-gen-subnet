import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from openai import APIError, APIResponseValidationError, AsyncOpenAI, InternalServerError
from pod_gateway.runpod import PodProvider, ProviderUnavailable, RunPodClient
from pydantic import SecretStr, ValidationError
from subnet_common.competition.match_report import DuelWinner
from subnet_common.competition.state import CompetitionState, RoundStage
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.testing import MockGitHubClient
from subnet_common.witness.models import Pod

import main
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

    outcomes = iter([DuelWinner.RIGHT, DuelWinner.RIGHT, DuelWinner.DRAW, DuelWinner.DRAW])

    async def score(*, vlm: AsyncOpenAI, **kwargs: object) -> tuple[DuelWinner, dict]:
        assert str(vlm.base_url) == "https://pod123-8000.proxy.runpod.net/v1/"
        assert "ready" in events
        events.append("duel")
        return next(outcomes), {}

    async def wait(timeout: float) -> bool:
        if "duel" in events:
            assert "delete" not in events
            events.append("verify")
            _deliver_passes(git, HK_A)
        return False

    with (
        patch("judge_service.judge_iteration.GitHubClient") as github,
        patch.object(RunPodClient, "http_client", return_value=httpx.Client(transport=httpx.MockTransport(runpod))),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=models),
        patch("judge_service.match_execution.evaluate_duel", side_effect=score),
        patch.object(shutdown, "wait", side_effect=wait),
    ):
        github.return_value.__aenter__.return_value = git
        await run_judge_iteration(managed, shutdown, NULL_DISCORD_NOTIFIER)

    assert events.count("create") == 1
    assert events.count("duel") == 4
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
    with (
        patch("judge_service.match_execution.evaluate_duel", return_value=(DuelWinner.DRAW, {})) as score,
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

    assert score.await_count == 2
    provider.create.assert_not_called()
    assert [call.args for call in provider.delete.call_args_list] == [(POD.id,), (POD.id,)]


async def test_commit_failure_keeps_pod_for_duels(managed: Settings, provider: Mock) -> None:
    git = _duels([])
    discord = AsyncMock()
    with (
        patch.object(git, "commit_files", side_effect=RuntimeError("Git offline")),
        pytest.raises(RuntimeError, match="Git offline"),
    ):
        await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), discord, provider)
    assert CompetitionState.model_validate_json(git.files["state.json"]).stage == RoundStage.DUELS
    discord.notify_round_finalized.assert_not_awaited()
    provider.delete.assert_not_called()


async def test_finalization_does_not_retry_over_a_new_round(managed: Settings, provider: Mock) -> None:
    git = _duels([])
    changed = CompetitionState(current_round=2, stage=RoundStage.OPEN).model_dump_json()
    original_sha = git.ref_sha

    async def commit(files: dict[str, str], message: str, branch: str, base_sha: str) -> str:
        git.ref_sha = "new-round"
        git.files["state.json"] = changed
        if base_sha != git.ref_sha:
            raise RuntimeError("Branch advanced")
        return await MockGitHubClient.commit_files(git, files, message, branch, base_sha)

    with patch.object(git, "commit_files", side_effect=commit) as write, pytest.raises(RuntimeError, match="advanced"):
        await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    write.assert_awaited_once()
    assert write.await_args.kwargs["base_sha"] == original_sha
    assert set(write.await_args.kwargs["files"]) == {"rounds/1/winner.json", "state.json"}
    assert git.files["state.json"] == changed
    assert "rounds/1/winner.json" not in git.files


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


@pytest.mark.parametrize("waiting_for", ["baseline", "verification"])
async def test_idle_duels_clean_up_previous_round_only(managed: Settings, provider: Mock, waiting_for: str) -> None:
    git = _world([HK_A])
    git.files = {path.replace("rounds/1/", "rounds/2/"): value for path, value in git.files.items()}
    git.files["state.json"] = CompetitionState(current_round=2, stage=RoundStage.DUELS).model_dump_json()
    if waiting_for == "baseline":
        del git.files["rounds/2/leader/generated.json"]
    else:
        git.files["rounds/2/matches_matrix.csv"] = f"left,right,margin\nleader,{HK_A},1.0"
    provider.list.return_value.append(Pod("current", "judge-94bafc07fa280ac6-r2", "vllm", "RUNNING", {}))
    shutdown = GracefulShutdown()

    def wait(timeout: float) -> None:
        provider.delete.assert_called_once_with(POD.id)
        shutdown.request_shutdown()

    with patch.object(shutdown, "wait", side_effect=wait):
        await judge_iteration(git, AsyncMock(), managed, shutdown, NULL_DISCORD_NOTIFIER, provider)
    provider.delete.assert_called_once_with(POD.id)
    provider.create.assert_not_called()


async def test_shutdown_during_inventory_prevents_allocation(managed: Settings, provider: Mock) -> None:
    shutdown = GracefulShutdown()

    def inventory(*, fresh: bool) -> list[Pod]:
        shutdown.request_shutdown()
        return []

    provider.list.side_effect = inventory
    provider.create.return_value = POD
    async with AsyncOpenAI(api_key="test-model") as client:
        with pytest.raises(asyncio.CancelledError):
            await judge_iteration(_duels([HK_A]), client, managed, shutdown, NULL_DISCORD_NOTIFIER, provider)
    provider.create.assert_not_called()


@pytest.mark.parametrize("number, stage", [(1, RoundStage.PAUSED), (2, RoundStage.DUELS)])
async def test_round_change_during_startup_stops_before_scoring(
    managed: Settings, provider: Mock, number: int, stage: RoundStage
) -> None:
    git = _duels([HK_A])
    shutdown = GracefulShutdown()
    changed = CompetitionState(current_round=number, stage=stage).model_dump_json()

    def advance(timeout: float) -> bool:
        git.ref_sha = "changed"
        git.files["state.json"] = changed
        return False

    responses = [httpx.Response(502), httpx.Response(200, json={"data": [{"id": MODEL}]})]
    with (
        patch.object(shutdown, "wait", side_effect=advance),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=responses),
        patch("judge_service.match_execution.evaluate_duel", return_value=(DuelWinner.DRAW, {})) as score,
    ):
        async with AsyncOpenAI(api_key="test-model") as client:
            await judge_iteration(git, client, managed, shutdown, NULL_DISCORD_NOTIFIER, provider)
    score.assert_not_awaited()
    assert not git.committed
    assert git.files["state.json"] == changed
    provider.delete.assert_called_once_with(POD.id)


@pytest.mark.parametrize("outage", [httpx.Response(503), httpx.Response(200, text="starting")])
async def test_outage_after_temporary_model_mismatch_is_retryable(
    managed: Settings, provider: Mock, outage: httpx.Response
) -> None:
    shutdown = GracefulShutdown()
    responses = [httpx.Response(200, json={"data": [{"id": "other-model"}]}), outage]
    with (
        patch.object(shutdown, "wait", side_effect=[False, TimeoutError]),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=responses),
        pytest.raises(ProviderUnavailable, match="timed out"),
    ):
        async with AsyncOpenAI(api_key="test-model") as client:
            await judge_iteration(_duels([HK_A]), client, managed, shutdown, NULL_DISCORD_NOTIFIER, provider)
    provider.delete.assert_called_once_with(POD.id)


async def test_readiness_timeout_releases_pod_without_scoring(managed: Settings, provider: Mock) -> None:
    managed.pod_startup_timeout_seconds = 1
    git = _duels([HK_A])
    with (
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", return_value=httpx.Response(503)),
        patch("judge_service.match_execution.evaluate_duel") as score,
        pytest.raises(ProviderUnavailable, match="timed out"),
    ):
        async with AsyncOpenAI(api_key="test-model") as client:
            await judge_iteration(git, client, managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    score.assert_not_awaited()
    provider.delete.assert_called_once_with(POD.id)
    assert not git.committed


@pytest.mark.parametrize(
    "response, error",
    [
        (httpx.Response(503, json={"error": {"message": "Model unavailable"}}), InternalServerError),
        (httpx.Response(200, text="<html>Backend unavailable</html>"), APIResponseValidationError),
        (httpx.Response(200, json={"error": {"message": "Model unavailable"}}), APIResponseValidationError),
        (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}), APIResponseValidationError),
    ],
)
async def test_inference_failure_after_readiness_leaves_match_unscored(
    managed: Settings, provider: Mock, response: httpx.Response, error: type[APIError]
) -> None:
    git = _duels([HK_A])

    def vlm(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        return response

    with (
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=vlm),
        pytest.raises(error),
    ):
        async with AsyncOpenAI(api_key="test-model", max_retries=0) as client:
            await judge_iteration(git, client, managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    assert not git.committed
    assert CompetitionState.model_validate_json(git.files["state.json"]).stage == RoundStage.DUELS


@pytest.mark.parametrize(
    "status, ready, retry_cleanup",
    [
        (401, False, False),
        (403, False, False),
        (401, True, False),
        (401, False, True),
        (200, False, True),
        (400, True, False),
        (422, True, True),
    ],
)
async def test_bad_configuration_releases_pod_and_waits_for_restart(
    managed: Settings, provider: Mock, status: int, ready: bool, retry_cleanup: bool
) -> None:
    managed.discord_webhook_url = None
    git = _duels([HK_A])
    provider.list.return_value = []
    provider.create.return_value = POD
    if retry_cleanup:
        provider.get.side_effect = [ProviderUnavailable("Confirmation unavailable"), None]
    if status == 200:
        managed.pod_startup_timeout_seconds = 3
    shutdown = GracefulShutdown()
    waits: list[float | None] = []

    async def wait(timeout: float | None = None) -> bool:
        if status == 200 and timeout is not None and not provider.delete.called:
            return await GracefulShutdown.wait(shutdown, timeout)
        waits.append(timeout)
        if timeout is None or len(waits) > 1:
            shutdown.request_shutdown()
        return shutdown.should_stop

    def vlm(request: httpx.Request) -> httpx.Response:
        if ready and request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        if status == 200:
            return httpx.Response(200, json={"data": [{"id": "wrong-model"}]})
        return httpx.Response(status)

    with (
        patch.object(main, "Settings", return_value=managed),
        patch.object(main, "setup_logging"),
        patch.object(main.NullDiscordNotifier, "notify_cycle_error") as notify,
        patch.object(main, "GracefulShutdown", return_value=shutdown),
        patch.object(shutdown, "setup_signal_handlers"),
        patch.object(shutdown, "wait", side_effect=wait),
        patch("judge_service.judge_iteration.GitHubClient") as github,
        patch("judge_service.judge_iteration.RunPodClient", return_value=provider),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=vlm),
    ):
        github.return_value.__aenter__.return_value = git
        await main.main()
    assert waits == ([managed.min_check_state_interval_seconds, None] if retry_cleanup else [None])
    if status in (400, 422):
        notify.assert_awaited_once()
        assert f"HTTP {status}" in str(notify.await_args.args[0])
    provider.create.assert_called_once()
    assert [call.args for call in provider.delete.call_args_list] == [(POD.id,)] * (2 if retry_cleanup else 1)
    assert not git.committed


@pytest.mark.parametrize("number, stage", [(1, RoundStage.PAUSED), (2, RoundStage.DUELS)])
async def test_external_transition_during_verification_releases_only_old_pod(
    managed: Settings, provider: Mock, number: int, stage: RoundStage
) -> None:
    git = _duels([HK_A])
    git.files["rounds/1/matches_matrix.csv"] = f"left,right,margin\nleader,{HK_A},1.0"
    shutdown = GracefulShutdown()
    changed = CompetitionState(current_round=number, stage=stage).model_dump_json()

    async def advance(timeout: float) -> bool:
        git.files["state.json"] = changed
        _deliver_passes(git, HK_A)
        return False

    if number == 2:
        provider.list.return_value.append(Pod("new", "judge-94bafc07fa280ac6-r2", "vllm", "RUNNING", {}))
    with patch.object(shutdown, "wait", side_effect=advance):
        await judge_iteration(git, AsyncMock(), managed, shutdown, NULL_DISCORD_NOTIFIER, provider)
    assert git.files["state.json"] == changed
    assert "rounds/1/winner.json" not in git.committed
    provider.delete.assert_called_once_with(POD.id)


@pytest.mark.parametrize("miners", [[], [HK_A]])
async def test_inventory_outage_delays_cleanup_only(managed: Settings, provider: Mock, miners: list[str]) -> None:
    git = _duels(miners)
    if miners:
        git.files["rounds/1/matches_matrix.csv"] = f"left,right,margin\nleader,{HK_A},0.0"
    provider.list.side_effect = ProviderUnavailable("inventory offline")
    with pytest.raises(ProviderUnavailable, match="inventory offline"):
        await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    assert "rounds/1/winner.json" in git.committed
    assert CompetitionState.model_validate_json(git.files["state.json"]).stage == RoundStage.FINALIZING
    provider.create.assert_not_called()


async def test_disjoint_views_resolve_without_a_gpu(managed: Settings, provider: Mock) -> None:
    git = _duels([HK_A])
    provider.list.return_value = []
    for hotkey, missing in [("leader", "p0"), (HK_A, "p1")]:
        path = f"rounds/1/{hotkey}/generated.json"
        generations = json.loads(git.files[path])
        generations[missing] = {"failure_reason": "generation failed"}
        git.files[path] = json.dumps(generations)
    await judge_iteration(git, AsyncMock(), managed, GracefulShutdown(), NULL_DISCORD_NOTIFIER, provider)
    report = json.loads(git.committed[f"rounds/1/{HK_A}/duels_leader.json"])
    assert [duel["winner"] for duel in report["duels"]] == ["right", "left"]
    provider.create.assert_not_called()


def test_incomplete_pod_settings_do_not_use_fixed_endpoint() -> None:
    with pytest.raises(ValidationError, match="JUDGE_GPU_ID"):
        Settings(
            GITHUB_REPO="test/repo",
            GITHUB_TOKEN=SecretStr("test"),
            OPENAI_API_KEY="test",
            JUDGE_POD_TEMPLATE_ID="example",
            JUDGE_GPU_ID=None,
        )
