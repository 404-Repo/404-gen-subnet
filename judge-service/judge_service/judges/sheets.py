"""Blind single-row comparison sheets for the two Astra presentations."""

import asyncio
from dataclasses import dataclass
from io import BytesIO

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


_GRAY = (128, 128, 128)
_BORDER = "#263440"


def _fit(image: Image.Image, size: int) -> Image.Image:
    delta = ImageChops.difference(image, Image.new("RGB", image.size, _GRAY))
    red, green, blue = delta.split()
    mask = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    box = mask.point(lambda value: 255 if value > 9 else 0).getbbox()
    return ImageOps.pad(image.crop(box), (size, size), method=Image.Resampling.LANCZOS, color=_GRAY)


@dataclass
class Panels:
    best: Image.Image
    grid: Image.Image

    @classmethod
    def from_views(cls, best: Image.Image, others: list[Image.Image]) -> "Panels":
        if len(others) != 6:
            raise ValueError("Expected six alternate views")
        grid = Image.new("RGB", (294, 196), _BORDER)
        for i, view in enumerate(others):
            grid.paste(_fit(view, 97), (i % 3 * 98, i // 3 * 98))
        return cls(_fit(best, 196), grid)


def comparison_sheets(reference: bytes, a: Panels, b: Panels) -> tuple[bytes, bytes]:
    """Swap whole candidate groups, keeping the reference and every view's orientation fixed."""
    with Image.open(BytesIO(reference)) as image:
        rgba = image.convert("RGBA")
    white = Image.new("RGB", rgba.size, "white")
    white.paste(rgba, mask=rgba.getchannel("A"))
    center = ImageOps.pad(white, (196, 196), method=Image.Resampling.LANCZOS, color="white")
    frame = Image.new("RGB", (1194, 202), _BORDER)
    frame.paste(center, (499, 3))
    pen = ImageDraw.Draw(frame)
    pen.rectangle((497, 0, 547, 23), fill="white")
    pen.line((548, 3, 548, 21), fill="#162235")
    pen.rectangle((498, 1, 530, 21), fill="black")
    pen.text((501, 1), "01", font=ImageFont.load_default(size=17), fill="white")

    def render(left: Panels, right: Panels) -> bytes:
        frame.paste(left.grid, (3, 3))
        frame.paste(left.best, (300, 3))
        frame.paste(right.best, (698, 3))
        frame.paste(right.grid, (897, 3))
        stream = BytesIO()
        frame.save(stream, format="PNG")
        return stream.getvalue()

    return render(a, b), render(b, a)


def _transient_error(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.is_server_error
    return isinstance(error, httpx.TransportError)


@retry(
    retry=retry_if_exception(_transient_error),
    wait=wait_exponential(max=4),
    stop=stop_after_attempt(3),
    reraise=True,
)
async def _download(http: httpx.AsyncClient, url: str) -> bytes:
    response = await http.get(url)
    response.raise_for_status()
    return response.content


def _decode_panels(views: bytes, grid: bytes) -> Panels:
    with Image.open(BytesIO(views)) as image:
        if image.size != (1080, 720):
            raise ValueError("Expected six 360px duel views")
        sheet = image.convert("RGB")
    tiles = [sheet.crop((x, y, x + 360, y + 360)) for y in (0, 360) for x in (0, 360, 720)]
    with Image.open(BytesIO(grid)) as published:
        if published.size != (1041, 1041):
            raise ValueError("Expected a 2×2 preview grid with 518px tiles")
        corner = published.crop((0, 0, 518, 518)).convert("RGB")
    return Panels.from_views(tiles[0], [*tiles[1:], corner])


async def _load_panels(http: httpx.AsyncClient, prefix: str) -> Panels:
    async with asyncio.TaskGroup() as group:
        views = group.create_task(_download(http, f"{prefix}/view.webp"))
        grid = group.create_task(_download(http, f"{prefix}/grid.png"))
    return await asyncio.to_thread(_decode_panels, views.result(), grid.result())


async def load_sheets(http: httpx.AsyncClient, prompt: str, left: str, right: str) -> tuple[bytes, bytes]:
    async with asyncio.TaskGroup() as group:
        reference = group.create_task(_download(http, prompt))
        a = group.create_task(_load_panels(http, left))
        b = group.create_task(_load_panels(http, right))
    return await asyncio.to_thread(comparison_sheets, reference.result(), a.result(), b.result())
