"""Private, durable progress for one ordered match."""

import hashlib
import json

from pydantic import BaseModel, Field
from subnet_common.competition.generations import GenerationResult
from subnet_common.competition.match_report import DuelReport, DuelWinner
from witness_client.state import save

from judge_service.judges.astra import EFFORT, MODEL, PROMPT
from judge_service.settings import Settings


class _Progress(BaseModel):
    revision: str
    completed: dict[str, DuelReport] = Field(default_factory=dict)


class MatchCheckpoint:
    def __init__(self, settings: Settings, round_num: int, left: str, right: str, revision: str) -> None:
        identity = [settings.github_repo, settings.github_branch, round_num, left, right, MODEL, EFFORT, PROMPT]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        directory = settings.codex_home / "judge-checkpoints"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path = directory / f"{key}.json"
        self._progress = (
            _Progress.model_validate_json(self._path.read_bytes())
            if self._path.exists()
            else _Progress(revision=revision)
        )

    @property
    def revision(self) -> str:
        return self._progress.revision

    @staticmethod
    def duel_key(prompt: str, left: GenerationResult, right: GenerationResult) -> str:
        inputs = [prompt, left.model_dump(), right.model_dump()]
        return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()

    def get(self, key: str) -> DuelReport | None:
        return self._progress.completed.get(key)

    def record(self, key: str, duel: DuelReport) -> None:
        if duel.winner == DuelWinner.SKIPPED:
            return
        # Workers share one event loop. Finish the atomic write before yielding to the next worker.
        self._progress.completed[key] = duel
        save(self._path, self._progress.model_dump_json().encode())

    def clear(self) -> None:
        self._path.unlink(missing_ok=True)
