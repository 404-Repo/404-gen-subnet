from pathlib import Path

import pytest
from pydantic import SecretStr

from judge_service.settings import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        GITHUB_TOKEN=SecretStr("test-token"),
        GITHUB_REPO="test/repo",
        LEADER_CODEX_HOME=tmp_path / "login",
        PAUSE_ON_STAGE_END=False,
    )
