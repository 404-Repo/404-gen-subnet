"""Round-scoped vLLM Pods for the judge."""

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator

from loguru import logger
from openai import APIError, AsyncOpenAI, AuthenticationError, PermissionDeniedError
from pod_gateway.runpod import PodProvider, ProviderUnavailable
from pydantic import BaseModel, ValidationError
from subnet_common.graceful_shutdown import GracefulShutdown
from subnet_common.witness.models import Pod

from judge_service.judges.multi_stage import MODEL
from judge_service.settings import Settings


class _ServedModel(BaseModel):
    id: str


class _ModelList(BaseModel):
    data: list[_ServedModel]


class WrongJudgeModel(RuntimeError):
    """The Pod served a different model through the startup deadline."""


class JudgePod:
    def __init__(self, provider: PodProvider, settings: Settings, round_num: int) -> None:
        self._provider = provider
        self._settings = settings
        scope = f"{settings.github_repo.lower()}:{settings.github_branch}"
        self._prefix = f"judge-{hashlib.sha256(scope.encode()).hexdigest()[:16]}-r"
        self._round_num = round_num
        self._name = f"{self._prefix}{round_num}"
        self._pod: Pod | None = None

    @property
    def active(self) -> bool:
        return self._pod is not None

    async def _owned_pods(self) -> AsyncIterator[Pod]:
        for pod in await asyncio.to_thread(self._provider.list, fresh=True):
            match = re.fullmatch(rf"{self._prefix}([0-9]+)", pod.name)
            if match and int(match[1]) <= self._round_num:
                yield pod

    async def cleanup_previous(self) -> None:
        """Retire older Pods while this round is waiting without inference."""
        if not self.active:
            async for pod in self._owned_pods():
                if pod.name != self._name:
                    await self._delete(pod)

    async def reconcile(self, *, duels: bool) -> None:
        """Recover the current round's Pod and retire leftover Pods for this competition branch."""
        async for pod in self._owned_pods():
            if (
                duels
                and pod.name == self._name
                and pod.status in {"PROVISIONING", "STARTING", "RUNNING"}
                and self._pod is None
            ):
                logger.info("Reusing judge Pod {} ({})", pod.id, pod.name)
                self._pod = pod
                continue
            await self._delete(pod)

    async def _delete(self, pod: Pod) -> None:
        logger.info("Terminating judge Pod {} ({})", pod.id, pod.name)
        await asyncio.to_thread(self._provider.delete, pod.id)
        if await asyncio.to_thread(self._provider.get, pod.id) is not None:
            raise ProviderUnavailable(f"Termination unconfirmed for judge Pod {pod.id}")
        logger.info("Terminated judge Pod {}", pod.id)

    async def terminate(self) -> None:
        if self._pod is None:
            # A restarted judge can finish from cached matches without calling ensure_ready.
            await self.reconcile(duels=False)
        else:
            await self._delete(self._pod)
            self._pod = None

    async def terminate_before_restart(self, shutdown: GracefulShutdown) -> None:
        """A configuration error stops the polling loop, so retry cleanup here."""
        while True:
            try:
                await self.terminate()
                return
            except ProviderUnavailable as error:
                logger.error("Judge Pod cleanup failed, retrying: {}", error)
                if await shutdown.wait(timeout=self._settings.min_check_state_interval_seconds):
                    return

    async def ensure_ready(self, client: AsyncOpenAI, shutdown: GracefulShutdown) -> None:
        """Do not let a cold or misconfigured model produce duel results."""
        if shutdown.should_stop:
            raise asyncio.CancelledError
        if self._pod is not None:
            return
        await self.reconcile(duels=True)
        if shutdown.should_stop:
            raise asyncio.CancelledError
        if self._pod is None:
            self._pod = await self._create()

        client.base_url = f"https://{self._pod.id}-8000.proxy.runpod.net/v1"
        await self._wait_for_model(client, shutdown)

    async def _create(self) -> Pod:
        logger.info("Requesting judge Pod {} with one {}", self._name, self._settings.gpu_id)
        pod = await asyncio.to_thread(
            self._provider.create,
            {
                "name": self._name,
                "templateId": self._settings.pod_template_id,
                "gpu": {"id": self._settings.gpu_id, "count": 1},
                "ports": ["8000/http"],
            },
        )
        if pod.name != self._name:
            raise ProviderUnavailable("RunPod did not confirm the requested judge Pod")
        logger.info("Created judge Pod {} ({})", pod.id, pod.name)
        return pod

    async def _wait_for_model(self, client: AsyncOpenAI, shutdown: GracefulShutdown) -> None:
        probe = client.with_options(timeout=10, max_retries=0)
        wrong_model = False
        try:
            async with asyncio.timeout(self._settings.pod_startup_timeout_seconds):
                while not shutdown.should_stop:
                    # A timeout during the next request cannot confirm an earlier mismatch.
                    wrong_model = False
                    models = await self._served_models(probe)
                    if models is not None and MODEL in models:
                        return
                    if models is not None:
                        wrong_model = bool(models)
                        logger.warning("Judge Pod {} is not serving {}", self._name, MODEL)
                    await shutdown.wait(timeout=10)
        except TimeoutError:
            if wrong_model:
                raise WrongJudgeModel(
                    f"vLLM did not serve {MODEL}. Check the RunPod template and restart the judge."
                ) from None
            await self.terminate()
            raise ProviderUnavailable(f"Judge Pod {self._name} timed out waiting for {MODEL}") from None
        raise asyncio.CancelledError

    async def _served_models(self, probe: AsyncOpenAI) -> set[str] | None:
        try:
            response = await probe.models.with_raw_response.list()
            models = _ModelList.model_validate_json(response.content)
        except (AuthenticationError, PermissionDeniedError):
            raise
        except (APIError, ValidationError) as error:
            logger.debug("Waiting for judge Pod {} ({})", self._name, type(error).__name__)
            return None
        return {model.id for model in models.data}
