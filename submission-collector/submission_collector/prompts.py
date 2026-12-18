import random
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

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
    v1_pool = await _get_prompts(git, "prompts.txt", ref)
    v2_pool = await _get_prompts(git, "prompts_v2.txt", ref)
    rng = random.Random(seed)  # nosec B311 # noqa: S311

    previous = {}
    carryover = []
    if round_num > 0:
        previous = await _get_prompts(git, f"rounds/{round_num - 1}/prompts.txt", ref)
        carryover = rng.sample(list(previous.values()), config.carryover_prompts)

    # An ID in both pools belongs to v2. Only carryovers may repeat the previous round.
    v2_candidates = [url for key, url in v2_pool.items() if key not in previous]
    v1_candidates = [url for key, url in v1_pool.items() if key not in previous and key not in v2_pool]
    v2 = rng.sample(v2_candidates, config.prompts_per_round // 2)
    v1 = rng.sample(v1_candidates, config.prompts_per_round - len(carryover) - len(v2))

    logger.info(f"Selected {len(carryover)} carryover + {len(v2)} v2 + {len(v1)} v1 prompts")
    return carryover + v2 + v1


async def _get_prompts(git: GitHubClient, path: str, ref: str) -> dict[str, str]:
    """Keep the first URL for each official prompt ID in file order."""
    content = await git.get_file(path, ref=ref)
    if content is None:
        raise FileNotFoundError(f"{path} not found")

    prompts: dict[str, str] = {}
    for line in content.splitlines():
        url = line.strip()
        if url:
            prompt_id = PurePosixPath(unquote(urlsplit(url).path)).stem
            prompts.setdefault(prompt_id, url)
    return prompts
