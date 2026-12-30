from abc import ABC, abstractmethod

from subnet_common.discord import DiscordWebhook


class DiscordNotifier(ABC):
    @abstractmethod
    async def notify_timeline_change(self, *, round_num: int, body: str) -> None: ...

    @abstractmethod
    async def notify_validation_requested(
        self, *, round_num: int, hotkey: str, defeated: str, margin: float
    ) -> None: ...

    @abstractmethod
    async def notify_round_finalized(self, *, round_num: int, winner: str, reason: str) -> None: ...

    @abstractmethod
    async def notify_cycle_error(self, error: Exception) -> None: ...


class WebhookDiscordNotifier(DiscordNotifier):
    def __init__(self, webhook_url: str) -> None:
        self._webhook = DiscordWebhook(webhook_url)

    async def notify_timeline_change(self, *, round_num: int, body: str) -> None:
        max_body_length = 4096 - len("```\n\n```")
        if len(body) > max_body_length:
            marker = "\n... (truncated)"
            body = body[: max_body_length - len(marker)] + marker
        await self._webhook.send_embed(
            title=f"Round {round_num} timeline",
            color=0x3498DB,
            description=f"```\n{body}\n```",
        )

    async def notify_validation_requested(self, *, round_num: int, hotkey: str, defeated: str, margin: float) -> None:
        await self._webhook.send_embed(
            title=f"Round {round_num} Validation Requested",
            color=0x9B59B6,
            description=f"`{hotkey[:10]}` defeated `{defeated[:10]}` by {margin:+.2%}",
        )

    async def notify_round_finalized(self, *, round_num: int, winner: str, reason: str) -> None:
        await self._webhook.send_embed(
            title=f"Round {round_num} Finalized",
            color=0x2ECC71,
            description=f"Winner: `{winner[:10]}`\nReason: {reason}",
        )

    async def notify_cycle_error(self, error: Exception) -> None:
        await self._webhook.send_embed(
            title="Judge Service Error",
            color=0xE74C3C,
            description=f"```{type(error).__name__}: {error}```",
        )


class NullDiscordNotifier(DiscordNotifier):
    async def notify_timeline_change(self, *, round_num: int, body: str) -> None:
        pass

    async def notify_validation_requested(self, *, round_num: int, hotkey: str, defeated: str, margin: float) -> None:
        pass

    async def notify_round_finalized(self, *, round_num: int, winner: str, reason: str) -> None:
        pass

    async def notify_cycle_error(self, error: Exception) -> None:
        pass


NULL_DISCORD_NOTIFIER = NullDiscordNotifier()
