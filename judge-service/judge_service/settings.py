from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    github_token: SecretStr = Field(..., alias="GITHUB_TOKEN", description="GitHub personal access token")
    github_repo: str = Field(
        ...,
        alias="GITHUB_REPO",
        description="Git repo with the current competition state",
    )
    github_branch: str = Field(default="main", alias="GITHUB_BRANCH", description="Git branch to commit to")

    min_check_state_interval_seconds: int = Field(
        default=120,
        alias="MIN_CHECK_STATE_INTERVAL",
        gt=0,
        description="Minimum interval between competition stage checks in seconds",
    )
    max_check_state_interval_seconds: int = Field(
        default=1800,
        alias="MAX_CHECK_STATE_INTERVAL",
        description="Maximum interval between competition stage checks in seconds",
    )

    codex_home: Path = Field(alias="LEADER_CODEX_HOME", description="Shared file-backed Codex login directory")
    codex: str = Field(default="codex", alias="CODEX", description="Codex executable for subscription refresh")
    openai_timeout_seconds: int = Field(default=240, alias="OPENAI_TIMEOUT", gt=0)
    max_concurrent_vlm_calls: int = Field(
        default=8, alias="MAX_CONCURRENT_VLM_CALLS", ge=1, le=8, description="Concurrent single-duel Astra requests"
    )

    pause_on_stage_end: bool = Field(
        default=False, alias="PAUSE_ON_STAGE_END", description="Pause for inspection or intervention on stage end"
    )

    discord_webhook_url: str | None = Field(
        default=None, alias="DISCORD_WEBHOOK_URL", description="Discord webhook URL for status notifications"
    )

    log_level: str = Field(default="DEBUG", alias="LOG_LEVEL", description="Logging level")

    @field_validator("codex_home")
    @classmethod
    def absolute_path(cls, value: Path) -> Path:
        return value.expanduser().resolve()
