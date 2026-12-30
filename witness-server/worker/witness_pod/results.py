"""Save final JavaScript, the public grid and the fitted duel sheet."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from typing import Literal

import httpx
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from renderer_client import RenderRejected
from subnet_common.competition.generations import GenerationResult
from subnet_common.witness.auth import AuthRejected

from .artifacts import ArtifactRepository
from .renderer import RENDER_REQUEST_TIMEOUT_SECONDS


class _DuelViews(BaseModel):
    count: Literal[6]
    images: list[str] = Field(min_length=6, max_length=6)


def _validate_grid(data: bytes) -> None:
    try:
        with Image.open(BytesIO(data), formats=["PNG"]) as grid:
            if grid.size != (1041, 1041):
                raise ValueError("Expected a 2×2 preview grid with 518px tiles")
            grid.load()
    except (ValueError, OSError) as error:
        raise RuntimeError("Renderer returned a malformed grid") from error


def _duel_reference(image: bytes) -> str:
    with Image.open(BytesIO(image)) as source:
        rgba = source.convert("RGBA")
    white = Image.new("RGB", rgba.size, "white")
    white.paste(rgba, mask=rgba.getchannel("A"))
    rgb = ImageOps.pad(white, (96, 96), method=Image.Resampling.LANCZOS, color="white")
    return base64.b64encode(rgb.tobytes()).decode("ascii")


def _duel_sheet(response: bytes) -> bytes:
    """Pack fitted, fixed, side, underside, rear and overhead views in row order."""
    sheet = Image.new("RGB", (1080, 720))
    try:
        views = _DuelViews.model_validate_json(response)
        for index, value in enumerate(views.images):
            raw = base64.b64decode(value, validate=True)
            with Image.open(BytesIO(raw), formats=["PNG"]) as tile:
                if tile.size != (360, 360):
                    raise ValueError("Expected a 360 by 360 duel view")
                sheet.paste(tile.convert("RGB"), (360 * (index % 3), 360 * (index // 3)))
    except (ValueError, OSError) as error:
        # A bad renderer reply is a retryable service failure, not an invalid submission.
        raise RuntimeError("Renderer returned malformed duel views") from error
    output = BytesIO()
    sheet.save(output, format="WEBP", quality=95, method=3)
    return output.getvalue()


class ResultSaver:
    def __init__(self, store: ArtifactRepository, endpoint: str) -> None:
        self.store, self.endpoint = store, endpoint

    async def save(self, prompt: str, source: str | None, image: bytes | None) -> GenerationResult:
        root = self.store.prefix(prompt)
        objects = self.store.objects
        result = GenerationResult(failure_reason="generation_failed")
        if source is not None:
            data = source.encode()
            if len(data) > 1024 * 1024:
                raise ValueError("Source exceeds 1 MiB")
            if image is None:
                raise ValueError("Final source requires the prompt image")
            await asyncio.to_thread(objects.put, f"{root}.js", data, "text/javascript")
            result = GenerationResult(js=f"{root}.js", size=len(data))
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(150, read=RENDER_REQUEST_TIMEOUT_SECONDS), trust_env=False,
                    headers={"X-Render-Purpose": "final"},
                ) as client:
                    grid = await client.post(
                        f"{self.endpoint}/render/grid", params={"lighting": "neutral"}, json={"source": source}
                    )
                    grid.raise_for_status()
                    await asyncio.to_thread(_validate_grid, grid.content)
                    reference = await asyncio.to_thread(_duel_reference, image)
                    duel = await client.post(
                        f"{self.endpoint}/render/duel", json={"source": source, "reference": reference}
                    )
                    duel.raise_for_status()
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 504:
                    raise AuthRejected("render_timeout", 504) from error
                if error.response.status_code != 422:
                    raise
                rejection = RenderRejected(error.response.text)
                result.failure_reason = "render_rejected"
                await asyncio.to_thread(self.store.update_result, prompt, result)
                raise rejection from error
            sheet = await asyncio.to_thread(_duel_sheet, duel.content)
            await asyncio.to_thread(objects.put, f"{root}/grid.png", grid.content, "image/png")
            await asyncio.to_thread(objects.put, f"{root}/view.webp", sheet, "image/webp")
            result.views = root
        await asyncio.to_thread(self.store.update_result, prompt, result)
        return result
