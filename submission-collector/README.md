# Submission Collector

Collects Python miner submissions from chain and records generated and submitted results.

Miners submit a repository and an exact commit containing root `main.py` with
`async generate(image: bytes, seed: int, witness: AsyncWitnessClient) -> str | None`,
plus supporting committed source. The operator supplies a fixed runtime and library set.
See the current [miner guide](../miner-reference/README.md) for the contract.

The collector freezes the on-chain `repo` (`owner/repo`) and full 40-character
`commit` in `submissions.json`. Source-copy CI consumes those immutable entries
separately; the collector does not execute miner code or install dependencies.

The Pod saves JavaScript, 12 judging views, a grid and embeddings in the existing
public R2 bucket (`404-gen`). It publishes one result index at
`<witness_storage_prefix>rounds/<full-round-name>/<hotkey>/submitted.json`, mapping prompt IDs to records
with four fields: `js`, `views`, `failure_reason` and `size`. The prompt ID is the
stem of its published prompt URL.

`witness_storage_prefix` comes from the round's `schedule.json`; its empty default
preserves official storage paths. An isolated branch can supply a prefix ending
in `/`. `generation_deadline_block` is required: an integer closes generation at
that block, while an explicit null keeps `miner_generation` open indefinitely.
`state.json`'s approximate `next_stage_eta` does not change that deadline.

The collector reads one complete index per miner over HTTP through `CDN_URL`,
expands the storage keys with that URL, and replaces `generated.json` for each miner
in Git. It needs no R2 credentials. A missing index (HTTP 404) or prompt entry becomes
`not_submitted`; an explicit `None` becomes `generation_failed`, and a renderer
rejection remains `render_rejected`. HTTP status errors, timeouts and connection
errors use five total attempts, waiting at least three seconds or longer when
`Retry-After` supplies a numeric delay in seconds. The concurrency slot is released
between attempts. Exhausted retries leave collection retryable.

When the competition's `config.json` sets `leader_generation_hotkey`, the collector
also reads the witness index under that operator hotkey. It requires a terminal
result for every official leader prompt before advancing to duels. The collector
writes the baseline to `rounds/{n}/leader/generated.json`, and the challenger list
in `submissions.json` contains the admitted miners.

## Algorithm

1. **OPEN stage**: Wait for `latest_reveal_block`, then collect valid submissions within the inclusive reveal window. Keep registered subnet hotkeys whose coldkey covers the conviction lock (default 100 alpha per submitting hotkey, aggregated by coldkey; multiple hotkeys are allowed). Preserve reveal-block ordering, generate the seed and select the configured number of prompts. Publish the admitted list, seed, prompts and MINER_GENERATION state in one Git commit. If none are admitted, transition to FINALIZING.

2. **MINER_GENERATION stage**: Wait for `generation_deadline_block`. Miners use the published seed and prompts to generate JavaScript and the runtime saves each final result through the witness Pod.

3. **COLLECTING stage**: Collect generated and submitted results and record their public URLs and status. Save each miner's collected index. Transition to DUELS when complete.

## State Files

Reads and writes to the competition Git repository:

| File | R/W | Description                            |
|------|-----|----------------------------------------|
| `state.json` | R/W | Current round and stage                |
| `config.json` | R | Competition configuration and optional leader generation hotkey |
| `prompts.txt` | R | Required v1 pool for the remaining prompts |
| `prompts_v2.txt` | R | Required v2 pool for half of `prompts_per_round`, rounded down |
| `rounds/{n}/schedule.json` | R | Round timing and storage prefix |
| `rounds/{n}/seed.json` | W | Random seed for prompt selection       |
| `rounds/{n}/prompts.txt` | R/W | Selected prompts, read by the next round for carryovers and exclusions |
| `rounds/{n}/submissions.json` | W | Admitted repo, exact commit, reveal block and round |
| `rounds/{n}/{hotkey}/generated.json` | W | JS URL, preview prefix, size and failure status |
| `rounds/{n}/leader/generated.json` | W | Collected leader baseline when configured |

Round 0 draws from both pools without carryovers. Later rounds keep `carryover_prompts` from the previous round and exclude all previous IDs from the fresh draws. Each pool must supply its full share of unique prompts before the collector can publish the round.

## Development
```bash
poetry install
poetry poe lint
```

## Running
```bash
poetry run python -m submission_collector.main
```
