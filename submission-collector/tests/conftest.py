import json

import pytest
from pydantic import SecretStr
from subnet_common.competition.config import CompetitionConfig
from subnet_common.competition.generations import GenerationsMap
from subnet_common.competition.schedule import RoundSchedule
from subnet_common.competition.state import CompetitionState, RoundStage
from subnet_common.git_batcher import GitBatcher
from subnet_common.testing import MockGitHubClient

from submission_collector.settings import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        GITHUB_TOKEN=SecretStr("test-token"),
        GITHUB_REPO="test/repo",
        DOWNLOAD_JITTER_SECONDS=0,
    )


@pytest.fixture
def git() -> MockGitHubClient:
    return MockGitHubClient()


def add_state(git: MockGitHubClient, stage: RoundStage, round_num: int = 1, **kwargs) -> CompetitionState:
    """Create a CompetitionState and store it in the mock git."""
    state = CompetitionState(current_round=round_num, stage=stage, **kwargs)
    git.files["state.json"] = state.model_dump_json()
    return state


def add_schedule(
    git: MockGitHubClient,
    round_num: int = 1,
    earliest_reveal_block: int = 100,
    latest_reveal_block: int = 200,
    generation_deadline_block: int | None = 500,
) -> RoundSchedule:
    """Create a RoundSchedule and store it in the mock git."""
    schedule = RoundSchedule(
        earliest_reveal_block=earliest_reveal_block,
        latest_reveal_block=latest_reveal_block,
        generation_deadline_block=generation_deadline_block,
    )
    git.files[f"rounds/{round_num}/schedule.json"] = schedule.model_dump_json()
    return schedule


def add_config(git: MockGitHubClient, **kwargs) -> CompetitionConfig:
    """Create a CompetitionConfig and store it in the mock git."""
    defaults = dict(
        name="test-comp",
        description="Test competition",
        first_evaluation_date="2025-01-01",
        last_competition_date="2025-12-31",
        generation_stage_minutes=180,
        win_margin=0.05,
        prompts_per_round=3,
        carryover_prompts=0,
    )
    defaults.update(kwargs)
    config = CompetitionConfig(**defaults)
    git.files["config.json"] = config.model_dump_json()
    return config


def add_prompts(git: MockGitHubClient, prompts: list[str], round_num: int | None = None) -> None:
    """Split global prompts between v1 and v2, or store a round's selected prompts."""
    if round_num is None:
        git.files["prompts.txt"] = "\n".join(prompts[::2])
        git.files["prompts_v2.txt"] = "\n".join(prompts[1::2])
    else:
        git.files[f"rounds/{round_num}/prompts.txt"] = "\n".join(prompts)


def make_commitment(
    repo: str = "test/model",
    commit: str = "a" * 40,
    block: int = 150,
) -> tuple[tuple[int, str], ...]:
    """Create a single commitment tuple as returned by subtensor."""
    data = json.dumps({"repo": repo, "commit": commit})
    return ((block, data),)


def make_get_block(block: int = 7200):
    """Factory to create a controllable get_block function."""

    async def get_block() -> int:
        return block

    return get_block


def make_get_commitments(commitments: dict | None = None):
    """Factory to create a controllable get_commitments function."""

    async def get_commitments() -> dict:
        return commitments or {}

    return get_commitments


def make_get_hotkey_owners(owners: dict[str, str] | None = None):
    """Factory to create a controllable get_hotkey_owners function (metagraph hotkey -> coldkey)."""

    async def get_hotkey_owners() -> dict[str, str]:
        return owners or {}

    return get_hotkey_owners


def make_get_locked_alpha(locked: dict[str, float] | None = None, default: float = 100.0):
    """Factory to create a controllable get_locked_alpha function.

    Without explicit locks, every coldkey has `default` ρ locked (enough for one hotkey).
    """

    async def get_locked_alpha(coldkey: str) -> float:
        if locked is None:
            return default
        return locked.get(coldkey, 0.0)

    return get_locked_alpha


class SpyCollectFn:
    """A collect_fn that tracks whether it was called."""

    def __init__(self) -> None:
        self.called: bool = False

    async def __call__(
        self,
        git_batcher: GitBatcher,
        state: CompetitionState,
        ref: str,
        settings: Settings,
    ) -> dict[str, GenerationsMap]:
        self.called = True
        return {}
