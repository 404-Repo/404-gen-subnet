# Judge Service

Decides round winners by comparing miner-generated 3D models against a reference image.

The service runs two layers:

- a **tournament loop** that turns many miners into a single round winner, and
- a **duel judge** that decides a single head-to-head match (one miner vs another, on one prompt).

This document focuses on the logic and reasoning behind each layer. The original Astra high prompt and voting rule live in [astra.py](judge_service/judges/astra.py).

## Round flow (tournament layer)

Each competitor provides one result bundle: miners use
`rounds/{n}/{hotkey}/generated.json`, and the previous leader uses
`rounds/{n}/leader/generated.json`. Both use the same result schema. The judge
compares the saved renders against the prompt image throughout the round.
How those outputs were produced is outside the judge's boundary.

1. **Qualification.** Miners play the base leader. A margin of at least
   `config.win_margin` qualifies them. Qualification follows the collector's order
   in `submissions.json`.
2. **Timeline.** Qualified miners play the current chain defender in that order.
   A margin of at least `win_margin` advances the challenger. Every local winner
   gets one validation request, including provisional leaders whose own checks
   are still pending.
   When no match is needed, the judge waits for validation or a source audit.
   If a rejection changes the defender, the judge plays only newly required
   timeline matches and reuses completed results.
3. **Eligibility.** A failed validation **or** a failed source audit rejects a
   candidate. Its successor is evaluated against the remaining chain using cached
   matches; changing defenders never requires another validation pass.
4. **Finalization.** Every local winner in the surviving chain must have both a
   passed validation and a passed source audit. Verification also requires a
   verified defender. Missing verdicts keep the round open. The base leader is the
   existing verified baseline; with no qualifiers it retains the round.

A single candidate-validation pass does not limit the number of timeline rebuilds,
miner matches, or model requests per duel.

## Judging and validation boundary

The judge owns tournament comparisons, match reports, ordering, caching and winner
selection. The validator owns replay execution, recorded request/response matching,
output verification and budget checks. The judge neither regenerates candidate
outputs nor compares a submission with a regenerated copy.

Validation uses its own Git request and result channels. For round 7:

`rounds/7/validation_requests.json` (judge writes, validator reads):

```json
[
  {"hotkey": "miner-a"},
  {"hotkey": "miner-b"}
]
```

Requests are append-only and deduplicated by hotkey within the round, including
across judge restarts. There is no defender or repeat index in a request.

`rounds/7/validation_results.json` (validator writes, judge reads):

```json
{
  "miner-a": {"verdict": "passed", "reason": ""},
  "miner-b": {"verdict": "failed", "reason": "Replay output differs for prompt chair"}
}
```

The round path and map key identify one validation result. The validator publishes
one terminal verdict per requested hotkey, retains previously published results
when adding candidates, and supplies a nonempty reason for a failure. A missing
file or missing hotkey means queued/in-progress validation: the judge waits. The
validator must leave infrastructure failures unresolved and retry them, rather
than publish a miner failure. Storage/read errors and malformed result files
propagate as service errors; the judge does not convert them into a rejection.

Source audit remains independent: its producer still uses `save_source_audits`
and writes `source_audit.json` as a list of `{hotkey, verdict, reason}` objects.
The judge reads it through `get_source_audits`. A source failure rejects immediately,
even if validation passed or is absent; a missing source audit blocks verification,
even when validation passed. A validation failure similarly rejects without waiting
for a source verdict. Neither service infers or overwrites the other's verdict.
The judge announces eligibility through timeline changes.

Final winner metadata comes from the submitted repository and commit, or the
existing leader record on a defense. `winner.json` needs no Docker image or GPU
declaration. The integrated round-manager uses this source identity and writes
`docker=""` for new leaders; the shared leader model retains that empty-default
string for legacy weight setters. The required producers are listed in
[shared/README.md](../shared/README.md#required-producers).

## Duel judge

For every successful submission, the witness saves `{views}/view.webp` and
`{views}/grid.png`. The fitted view is the large panel. Five other frames and
the upper-left corner of the published grid supply the six smaller panels.
Both files must be present. Start the new judge on a round whose miners and
leader all use the updated final save. Earlier rounds lack fitted views.

For each prompt with two usable previews, the service sends two independent
single-row PNGs to `gpt-6.3-astra` with high reasoning and high image detail.
The first puts the defender on the left and the challenger on the right.
The second exchanges their complete view groups. The reference stays fixed
in the center. Neither request includes miner identities, file URLs, previous
responses or tools.

Each response is one line, `01 L`, `01 R` or `01 D`. The match report's
`detail` records the model, reasoning effort and both screen votes (`ab`, `ba`).
For each completed comparison, `detail.usage.ab` and `detail.usage.ba` contain
the provider's `input_tokens` and `output_tokens`. Sum both orders across
the duels for a match total. Automatic verdicts use no tokens. The report
covers the completed match and excludes any abandoned attempts.

| First vote | Swapped vote | Winner | Net score |
|---|---|---|---|
| L | R | Defender | −1 |
| R | L | Challenger | +1 |
| All other valid combinations | | Draw | 0 |

A missing preview gives the other miner the win. Two missing previews draw.
These cases use no subscription requests. A match with two previews for each
of 128 prompts uses 256 requests. Divide the net score by the number of prompts
for the match margin. Advancement still uses the competition's `win_margin`.

When generation owns the login, the judge defers until its next poll. On a
429, a streamed quota error or an exhausted primary or secondary window,
the judge stops starting requests. In-flight requests finish under the same
lock. Both controllers respect the latest reset time in `subscription.retry`.
A limit without a usable reset time defers work for at least one poll interval.

A failed download or invalid response stops the match and reports a cycle
error. The judge saves each completed duel atomically in
`$LEADER_CODEX_HOME/judge-checkpoints/<hash>.json`. Keep that directory
across restarts. On retry the judge reuses completed verdicts and token counts
in any completion order, skipping both image downloads and model calls.
A duel interrupted between votes repeats both orders.

Checkpoints are specific to the repository, branch, round, ordered miner pair,
model, reasoning effort and judge prompt. The match retains its original Git
revision for reference images. A changed prompt URL or generation record
requires a new verdict for that duel. Only complete matches go to Git.
The judge clears the checkpoint after the match matrix is committed.
Switch judges at a round boundary because the matrix is keyed by miner pair
within a round.

## State files

The service reads from and writes to the competition Git repository:

| File | R/W | Description |
|------|-----|-------------|
| `state.json` | R/W | Current round and stage |
| `rounds/{n}/matches_matrix.csv` | R/W | All match results |
| `rounds/{n}/validation_requests.json` | W | One validation request per local winner (validator consumes) |
| `rounds/{n}/{hotkey}/generated.json` | R | Miner's Three.js results, views and failure details |
| `rounds/{n}/leader/generated.json` | R | Previous leader's single result bundle for this round's prompts |
| `rounds/{n}/validation_results.json` | R | Validator's terminal passed/failed result per hotkey; absent while pending |
| `rounds/{n}/source_audit.json` | R | Source-level audit results (independent check on the published code) |
| `rounds/{n}/{hotkey}/duels_*.json` | W | Detailed match reports |
| `rounds/{n}/winner.json` | W | Winner hotkey and submitted source repository/commit |

## Configuration

Set these variables in the service environment or `judge-service/.env`.

| Variable | Purpose |
|---|---|
| `GITHUB_REPO`, `GITHUB_TOKEN` | Competition repository and a token that can write round results |
| `GITHUB_BRANCH` | Competition branch, default `main` |
| `LEADER_CODEX_HOME` | Same durable file-backed Codex login directory as leader generation |
| `MIN_CHECK_STATE_INTERVAL` | Seconds between polls while the login is busy, default 120 |
| `CODEX` | Codex executable for refreshing the login, default `codex` |
| `OPENAI_TIMEOUT` | Timeout in seconds for each subscription request, default 240 |
| `MAX_CONCURRENT_VLM_CALLS` | Concurrent duels, each with one active request at a time, 1–8, default 8 |
| `DISCORD_WEBHOOK_URL` | Optional notifications for the operator |

Run the judge and [leader generation controller](../leader-generation-service/README.md#shared-subscription)
as the same user on the same host. Set `LEADER_CODEX_HOME` to the same absolute
directory for both. Use the same pinned Codex CLI. If provisioning a new login,
sign in once before starting either controller.

```bash
CODEX_HOME="$LEADER_CODEX_HOME" codex -c 'cli_auth_credentials_store="file"' login
```

Start leader generation first and let it finish startup cleanup before
starting the judge. A generation Pod reserves the login until its cleanup
is confirmed, including across controller restarts. The judge shares one
exclusive lock across its active requests and releases it after the last
request finishes.

The service uses the generation client's subscription login and refresh helper,
request serializer and response decoder. Inference goes directly to the Codex
Responses endpoint. It requires no API key, vLLM server, wallet or witness pod.

## Development

Install the [local client prerequisites](../witness-client/DEVELOPMENT.md)
and run these commands from `judge-service`.

```bash
poetry install
poetry poe lint
poetry poe test
```

## Running

```bash
poetry run python main.py
```
