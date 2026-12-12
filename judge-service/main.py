import asyncio
import sys
from datetime import UTC, datetime

from loguru import logger
from openai import AuthenticationError, PermissionDeniedError
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.utils import calculate_wait_time, format_duration

from judge_service.discord import DiscordNotifier, NullDiscordNotifier, WebhookDiscordNotifier
from judge_service.judge_iteration import run_judge_iteration
from judge_service.settings import Settings


def setup_logging(log_level: str) -> None:
    logger.remove()

    logger.add(
        sys.stdout,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> "
        "| <level>{level: <8}</level> "
        "| <cyan>{name}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>",
        level=log_level,
        colorize=True,
    )


async def main() -> None:
    settings = Settings()
    setup_logging(log_level=settings.log_level)

    shutdown = GracefulShutdown()
    shutdown.setup_signal_handlers()

    discord: DiscordNotifier = (
        WebhookDiscordNotifier(settings.discord_webhook_url) if settings.discord_webhook_url else NullDiscordNotifier()
    )

    logger.info("Judge service started")

    while not shutdown.should_stop:
        next_stage_eta: datetime | None = None
        try:
            next_stage_eta = await run_judge_iteration(settings=settings, shutdown=shutdown, discord=discord)
        except asyncio.CancelledError:
            break
        except (AuthenticationError, PermissionDeniedError):
            error = RuntimeError("vLLM rejected the judge credentials. Correct the key and restart the judge.")
            logger.error(str(error))
            await discord.notify_cycle_error(error)
            await shutdown.wait()
            break
        except Exception as e:
            logger.exception(f"Judge cycle failed with {e}")
            await discord.notify_cycle_error(e)
            if settings.runpod_api_key is not None:
                # Retry failed provisioning or cleanup at the minimum polling interval.
                next_stage_eta = datetime.now(UTC)

        wait_seconds = calculate_wait_time(
            eta=next_stage_eta,
            min_wait_seconds=settings.min_check_state_interval_seconds,
            max_wait_seconds=settings.max_check_state_interval_seconds,
        )
        logger.debug(f"Next cycle in {format_duration(wait_seconds)}")
        await shutdown.wait(timeout=wait_seconds)

    logger.info("Judge stopped gracefully")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"Unexpected error: {e}")
        sys.exit(1)
