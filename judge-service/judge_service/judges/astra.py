"""One independent Codex Responses request per presentation of a duel."""

import asyncio
import base64
import re
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from email.utils import parsedate_to_datetime
from typing import Final

import httpx
from loguru import logger
from subnet_common.competition.match_report import DuelWinner
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.subscription import SubscriptionBusy, defer_subscription, run_in_thread, subscription
from witness_client.auth import subscription_credentials
from witness_client.errors import WitnessError
from witness_client.request import PROVIDERS, serialize_body
from witness_client.response import completed_response

from judge_service.settings import Settings


MODEL = "gpt-6.3-astra"
EFFORT: Final = "high"
# Keep the wording, including the row count, identical to the single-duel benchmark.
PROMPT = (
    "Act solely as a blind visual classifier. No tools, files or commentary. Each numbered horizontal row is an "
    "independent 3D reconstruction duel. Center on white = target image. Gray panels immediately left and right = "
    "best views of two candidate 3D models. Six smaller views at each outer edge show that side's same model "
    "from other angles. Judge which more faithfully reproduces the target as a coherent 3D object. Compare "
    "silhouette, proportions, arrangement, distinctive parts and details, colors and materials. Check extra views "
    "for broken, missing, flat or disconnected geometry. Allow for camera and lighting. Pick L or R only for a "
    "meaningful overall advantage, including when both are flawed. Pick D for comparable fidelity or offsetting "
    "strengths. Do not decide on tiny differences. No quota. Return only one line per row, in ascending order, "
    "as two-digit number then a space then L, R or D. There are 1 rows total."
)


def _request_body(png: bytes) -> bytes:
    image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return serialize_body(
        {
            "model": MODEL,
            "reasoning": {"effort": EFFORT},
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "detail": "high", "image_url": image},
                        {"type": "input_text", "text": PROMPT},
                    ],
                }
            ],
            "stream": True,
            "service_tier": "default",
        },
        "codex",
    )


def _header_reset_time(response: httpx.Response, settings: Settings) -> float | None:
    """Check both windows and Retry-After before reading the response body."""
    now = time.time()
    resets: list[float] = []
    for window in ("primary", "secondary"):
        prefix = f"x-codex-{window}-"
        used = response.headers.get(prefix + "used-percent", "0")
        if used.replace(".", "", 1).isdigit() and float(used) >= 100:
            delay = response.headers.get(prefix + "reset-after-seconds", "")
            seconds = float(delay) if delay.replace(".", "", 1).isdigit() else 0
            resets.append(now + (seconds or settings.min_check_state_interval_seconds))
    if response.status_code == 429:
        resets.append(now + settings.min_check_state_interval_seconds)
        retry = response.headers.get("Retry-After")
        if retry:
            if retry.replace(".", "", 1).isdigit():
                resets.append(now + float(retry))
            else:
                try:
                    resets.append(parsedate_to_datetime(retry).timestamp())
                except (ValueError, OverflowError):
                    logger.warning("Subscription rate limit returned an invalid Retry-After")
    return max(resets, default=None)


def _body_reset_time(response: httpx.Response) -> float | None:
    if not response.headers.get("content-type", "").startswith("application/json"):
        return None
    try:
        payload = response.json()
    except ValueError:
        logger.warning("Subscription rate limit returned invalid JSON")
        return None
    if not isinstance(payload, dict) or not isinstance(error := payload.get("error"), dict):
        return None
    resets: list[float] = []
    if isinstance(error.get("resets_at"), (int, float)):
        resets.append(float(error["resets_at"]))
    if isinstance(error.get("resets_in_seconds"), (int, float)):
        resets.append(time.time() + float(error["resets_in_seconds"]))
    return max(resets, default=None)


class AstraJudge:
    def __init__(self, http: httpx.AsyncClient, settings: Settings, shutdown: GracefulShutdown) -> None:
        self._http = http
        self._settings = settings
        self._shutdown = shutdown
        self._login_lock = asyncio.Lock()
        self._lease = ExitStack()
        self._active = 0
        self._retry_until = 0.0

    @contextmanager
    def _request_slot(self) -> Iterator[None]:
        # Overlapping requests on this event loop share one exclusive file lock.
        if not self._active:
            self._lease.enter_context(subscription(self._settings.codex_home))
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._lease.close()

    @property
    def rate_limited(self) -> bool:
        # One judge per service iteration. Only the next iteration can resume after a reset.
        return self._retry_until > 0

    def _check_ready(self) -> None:
        if self._shutdown.should_stop:
            raise asyncio.CancelledError
        if self.rate_limited:
            raise SubscriptionBusy("Subscription limit reached, awaiting reset")

    def _defer(self, reset: float) -> None:
        # A later reply from a different worker must not shorten the cooldown.
        if reset > self._retry_until:
            self._retry_until = reset
            defer_subscription(self._settings.codex_home, reset)

    async def _vote(self, png: bytes) -> tuple[str, dict[str, int]]:
        settings = self._settings
        with self._request_slot():
            # Only the login helper may refresh the shared credentials.
            async with self._login_lock:
                self._check_ready()
                token, account = await run_in_thread(subscription_credentials, settings.codex_home, settings.codex)
            self._check_ready()
            host, path = PROVIDERS["codex"]
            async with self._http.stream(
                "POST",
                f"https://{host}{path}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "ChatGPT-Account-Id": account,
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                content=_request_body(png),
            ) as response:
                reset = _header_reset_time(response, settings)
                if reset is not None:
                    self._defer(reset)
                await response.aread()
                if response.status_code == 429:
                    body_reset = _body_reset_time(response)
                    if body_reset is not None:
                        self._defer(body_reset)
                    raise SubscriptionBusy("Subscription rate limit reached")
                response.raise_for_status()
            try:
                text, answer = completed_response(response.content)
            except WitnessError as error:
                if error.provider_code in {"rate_limit_exceeded", "usage_limit_reached", "insufficient_quota"}:
                    if reset is None:
                        self._defer(time.time() + settings.min_check_state_interval_seconds)
                    raise SubscriptionBusy("Subscription usage limit reached") from None
                raise
            if answer.model != MODEL or not answer.reasoning or answer.reasoning.effort != EFFORT:
                raise ValueError("Unexpected Astra model or reasoning effort")
            match = re.fullmatch(r"\s*01\s+([LRD])\s*", text)
            if not match:
                raise ValueError("Expected one Astra vote for row 01")
            usage = answer.usage
            if not usage or usage.input_tokens <= 0 or usage.output_tokens <= 0:
                raise ValueError("Expected Astra input and output token counts")
            return match[1], {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}

    async def compare(self, ab: bytes, ba: bytes) -> tuple[DuelWinner, dict]:
        """Only a win for the same candidate in both orders counts."""
        first, ab_usage = await self._vote(ab)
        second, ba_usage = await self._vote(ba)
        winner = {
            ("L", "R"): DuelWinner.LEFT,
            ("R", "L"): DuelWinner.RIGHT,
        }.get((first, second), DuelWinner.DRAW)
        return winner, {
            "model": MODEL,
            "effort": EFFORT,
            "ab": first,
            "ba": second,
            "usage": {"ab": ab_usage, "ba": ba_usage},
        }
