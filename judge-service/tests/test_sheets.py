from io import BytesIO

import httpx
import pytest
from PIL import Image, ImageChops

from judge_service.judges.sheets import Panels, comparison_sheets, load_sheets


def _panels(color: str) -> Panels:
    image = Image.new("RGB", (40, 40), "#808080")
    image.paste(color, (10, 10, 20, 30))
    image.paste("black", (20, 10, 30, 30))
    return Panels.from_views(image, [image] * 6)


def test_swapped_sheets_keep_the_target_and_exchange_whole_groups() -> None:
    reference = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    reference.paste("green", (5, 5, 35, 15))
    data = BytesIO()
    reference.save(data, format="PNG")
    first, second = comparison_sheets(data.getvalue(), _panels("red"), _panels("blue"))
    ab = Image.open(BytesIO(first))
    ba = Image.open(BytesIO(second))
    assert ab.size == ba.size == (1194, 202)
    assert ab.getpixel((597, 101)) == (0, 128, 0)
    assert ab.getpixel((504, 101)) == (255, 255, 255)
    assert ab.getpixel((320, 101)) == (255, 0, 0)
    assert ab.getpixel((720, 101)) == (0, 0, 255)
    assert ab.getpixel((470, 101)) == (0, 0, 0)

    for x, y, width in [(497, 497, 200), (3, 897, 294), (300, 698, 196), (897, 3, 294), (698, 300, 196)]:
        before = ab.crop((x, 0, x + width, 202))
        after = ba.crop((y, 0, y + width, 202))
        assert ImageChops.difference(before, after).getbbox() is None


def _image_bytes(image: Image.Image, fmt: str = "PNG") -> bytes:
    stream = BytesIO()
    image.save(stream, format=fmt, lossless=True)
    return stream.getvalue()


async def test_final_save_uses_fitted_view_first_and_grid_corner_last() -> None:
    source = Image.new("RGB", (1080, 720))
    for i in range(6):
        x, y = 360 * (i % 3), 360 * (i // 3)
        source.paste((i * 40, 0, 0), (x, y, x + 360, y + 360))
    grid = Image.new("RGB", (1041, 1041), "white")
    grid.paste("lime", (0, 0, 518, 518))
    files = {
        "/reference.png": _image_bytes(Image.new("RGB", (20, 20), "white")),
        "/left/view.webp": _image_bytes(source, "WEBP"),
        "/right/view.webp": _image_bytes(Image.new("RGB", source.size, "blue"), "WEBP"),
        "/left/grid.png": _image_bytes(grid),
        "/right/grid.png": _image_bytes(grid),
    }

    def get(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=files.pop(request.url.path))

    async with httpx.AsyncClient(base_url="https://cdn", transport=httpx.MockTransport(get)) as http:
        first, second = await load_sheets(http, "/reference.png", "/left", "/right")
    assert not files
    for sheet, x, best, other in [(first, 3, 300, 698), (second, 897, 698, 300)]:
        row = Image.open(BytesIO(sheet))
        assert row.getpixel((best + 98, 101)) == (0, 0, 0)
        assert row.getpixel((other + 98, 101)) == (0, 0, 255)
        for i in range(5):
            assert row.getpixel((x + 48 + 98 * (i % 3), 51 + 98 * (i // 3))) == ((i + 1) * 40, 0, 0)
        assert row.getpixel((x + 244, 149)) == (0, 255, 0)


async def test_invalid_fitted_sheet_stops_judging() -> None:
    invalid = _image_bytes(Image.new("RGB", (100, 100)))
    async with httpx.AsyncClient(
        base_url="https://cdn", transport=httpx.MockTransport(lambda _: httpx.Response(200, content=invalid))
    ) as http:
        with pytest.raises(ExceptionGroup) as failure:
            await load_sheets(http, "/reference.png", "/left", "/right")
    assert failure.value.subgroup(ValueError) is not None
