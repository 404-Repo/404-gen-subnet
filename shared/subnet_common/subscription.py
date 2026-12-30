"""Exclusive use of one durable Codex login by the local service controllers."""

import asyncio
import contextvars
import fcntl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import ParamSpec, TypeVar


P = ParamSpec("P")
T = TypeVar("T")


class SubscriptionBusy(RuntimeError):
    """Retry at a later service iteration, without accessing credentials."""


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as stream:
        path.chmod(0o600)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SubscriptionBusy("Another service owns this state or subscription login") from None
        yield


def generation_claim(home: Path) -> Path:
    # A remote Pod can outlive its controller's flock. Only confirmed cleanup ends this claim.
    return home / "generation.active"


def defer_subscription(home: Path, until: float) -> None:
    """Persist a provider reset time under the subscription lock."""
    pending = home / "subscription.retry.tmp"
    pending.write_text(str(until))
    pending.replace(home / "subscription.retry")


@contextmanager
def subscription(home: Path, *, maintenance: bool = False) -> Iterator[None]:
    """Serialize login access. Only the generation controller can maintain its own Pod's login."""
    with exclusive_lock(home / "subscription.lock"):
        if not maintenance:
            if generation_claim(home).exists():
                raise SubscriptionBusy("Generation Pod cleanup pending")
            reset = home / "subscription.retry"
            if reset.exists():
                if time.time() < float(reset.read_text()):
                    raise SubscriptionBusy("Subscription limit reached, awaiting reset")
                reset.unlink()
        yield


async def run_in_thread(operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Finish in-flight credential or provider work before cancellation can release ownership."""
    context = contextvars.copy_context()

    def invoke() -> T:
        return context.run(operation, *args, **kwargs)

    future = asyncio.get_running_loop().run_in_executor(None, invoke)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled():
                raise
            cancelled = True
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        else:
            if cancelled:
                raise asyncio.CancelledError
            return result
