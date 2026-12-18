import random

from loguru import logger
from subnet_common.competition.config import CompetitionConfig
from subnet_common.github import GitHubClient


async def select_prompts(
    git: GitHubClient,
    round_num: int,
    config: CompetitionConfig,
    seed: int,
    ref: str,
) -> list[str]:
    """Keep carryovers, draw half the round from v2 and fill the rest from v1."""
    v1_pool = await _require_prompts(git, "prompts.txt", ref)
    v2_pool = await _require_prompts(git, "prompts_v2.txt", ref)
    rng = random.Random(seed)  # nosec B311 # noqa: S311

    previous_prompts = []
    carryover = []
    if round_num > 0:
        previous_prompts = await _require_prompts(git, f"rounds/{round_num - 1}/prompts.txt", ref)
        carryover = rng.sample(previous_prompts, config.carryover_prompts)

    # Only carryovers may repeat the previous round.
    previous_urls = set(previous_prompts)
    v2_candidates = [url for url in v2_pool if url not in previous_urls]
    v1_candidates = [url for url in v1_pool if url not in previous_urls]
    v2 = rng.sample(v2_candidates, config.prompts_per_round // 2)
    v1 = rng.sample(v1_candidates, config.prompts_per_round - len(carryover) - len(v2))

    logger.info(f"Selected {len(carryover)} carryover + {len(v2)} v2 + {len(v1)} v1 prompts")
    return carryover + v2 + v1


async def _get_prompts(git: GitHubClient, path: str, ref: str) -> list[str] | None:
    """Fetch prompts from the given path."""
    content = await git.get_file(path, ref=ref)
    if content is None:
        return None
    return [line.strip() for line in content.splitlines() if line.strip()]


async def _require_prompts(git: GitHubClient, path: str, ref: str) -> list[str]:
    """Fetch prompts, raising if not found."""
    prompts = await _get_prompts(git, path, ref)
    if prompts is None:
        raise FileNotFoundError(f"{path} not found")
    return prompts
