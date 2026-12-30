"""Final saving through authenticated local services; no provider or R2 traffic."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shutil
import threading
from contextlib import ExitStack
from functools import partial
from io import BytesIO
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from PIL import Image
from renderer_client import ArtifactClient, ArtifactUnavailable, RenderRejected, RenderUnavailable
from subnet_common.competition.generations import GenerationResult, GenerationsAdapter, read_completed_prompts
from subnet_common.witness.auth import AuthRejected
from subnet_common.witness.models import Scope
from subnet_common.witness.state import Snapshot
from support import MemoryState
from test_service import Harness
from witness_pod.artifacts import ArtifactRepository, SubmissionContext
from witness_pod.renderer import RENDER_REQUEST_TIMEOUT_SECONDS
from witness_pod.results import ResultSaver

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN3sAAAAASUVORK5CYII=")
SOURCE = "export default function generate(THREE) { return new THREE.Mesh(new THREE.BoxGeometry(.5,.5,.5)); }"
IMAGE = "sha256:" + "a" * 64
COMMIT = "c" * 40


def _png(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


GRID = _png(Image.new("RGB", (1041, 1041), "gray"))
DUEL_COLORS = ("red", "green", "blue", "yellow", "black", "white")
DUEL_FRAMES = [
    base64.b64encode(_png(Image.new("RGB", (360, 360), color))).decode() for color in DUEL_COLORS
]


async def enable(
    fixture: Harness, *, fail_first_render: bool = False,
    failure_status: int = 503,
    render_delay: float = 0,
    duel_wait: tuple[asyncio.Event, asyncio.Event] | None = None,
    fail_first_duel: bool = False,
    prompt_ids: dict[str, str] | None = None,
) -> list[str]:
    rendered: list[str] = []
    async def backend(request: web.Request) -> web.Response:
        nonlocal fail_first_render, fail_first_duel
        await asyncio.sleep(render_delay)
        if fail_first_render:
            fail_first_render = False
            return web.json_response(
                {"error": "render_timeout" if failure_status == 504 else "renderer_unavailable"},
                status=failure_status,
            )
        source = (await request.json())["source"]
        if source == "invalid":
            return web.json_response({"error": "validation_failed", "failures": []}, status=422)
        if request.path == "/render/duel":
            if duel_wait is not None:
                started, release = duel_wait
                started.set()
                await release.wait()
            if fail_first_duel:
                fail_first_duel = False
                return web.json_response({"error": "renderer_unavailable"}, status=503)
            return web.json_response({"count": 6, "images": DUEL_FRAMES})
        rendered.append(source)
        grid = GRID if request.headers.get("X-Render-Purpose") == "final" else PNG
        return web.Response(body=grid, content_type="image/png")

    app = web.Application()
    app.router.add_post("/render/duel", backend)
    app.router.add_post("/render/grid", backend)
    origin = await fixture.listen(app, None)
    runtime, service = fixture.runtimes[-1], fixture.services[-1]
    service.renderer_url = origin + "/render/grid"
    service.artifacts = ArtifactRepository(
        fixture.state,
        runtime.scope,
        index=fixture.state,
        seed=42,
        prompt_ids=({hashlib.sha256(fixture.image).hexdigest(): hashlib.sha256(fixture.image).hexdigest()}
                    if prompt_ids is None else prompt_ids),
    )
    service.result_saver = ResultSaver(service.artifacts, origin)
    # These transport fixtures use short text identifiers in place of prompt PNGs.
    fixture.monkeypatch.setattr("witness_pod.results._duel_reference", lambda _: "fixture")
    return rendered


def client(
    fixture: Harness, transport: httpx.BaseTransport, *, prompt_image: bytes | None = None, timeout: float = 150,
) -> ArtifactClient:
    image = fixture.image if prompt_image is None else prompt_image
    return ArtifactClient(
        "https://witness.internal",
        renderer_id=IMAGE,
        prompt_sha256=hashlib.sha256(image).hexdigest(),
        prompt_image=image,
        seed=42,
        transport=transport,
        timeout=timeout,
    )


@pytest.mark.parametrize("operation", ["preview", "save"])
def test_worker_recovers_after_renderer_response_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture, render_delay=0.4)
                runtime, service = fixture.runtimes[-1], fixture.services[-1]
                original_client = httpx.AsyncClient

                def renderer_client(
                    *, timeout: httpx.Timeout | float, trust_env: bool, headers: dict[str, str] | None = None,
                ) -> httpx.AsyncClient:
                    scaled = httpx.Timeout(timeout)
                    if scaled.read is not None:
                        scaled.read /= 1000
                    return original_client(timeout=scaled, trust_env=trust_env, headers=headers)

                monkeypatch.setattr("witness_pod.results.httpx.AsyncClient", renderer_client)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    with pytest.raises(RenderUnavailable):
                        if operation == "preview":
                            await asyncio.to_thread(renderer.render, SOURCE)
                        else:
                            await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert runtime.rendering == 0
                    assert not service._save_lock.locked()
                    with pytest.raises(ArtifactUnavailable) as pending:
                        await asyncio.to_thread(renderer.get_submission)
                    assert pending.value.status == 404
                    await enable(fixture)
                    if operation == "preview":
                        assert await asyncio.to_thread(renderer.render, SOURCE) == PNG
                    else:
                        saved = await asyncio.to_thread(renderer.save_final, SOURCE)
                        assert saved["views"] and saved["failure_reason"] is None
                    runtime.drain()
                    assert runtime.tick()

    asyncio.run(scenario())


@pytest.mark.parametrize("render_error", [None, 422, 504, "missing", "size", "grid_size", "grid_truncated"])
def test_result_saver_publishes_the_grid_and_fitted_duel_sheet(
    monkeypatch: pytest.MonkeyPatch, render_error: int | str | None,
) -> None:
    state = MemoryState()
    reference = Image.new("RGBA", (2, 1), (255, 0, 0, 0))
    reference.putpixel((1, 0), (0, 0, 255, 255))
    image = _png(reference)
    prompt = hashlib.sha256(image).hexdigest()
    store = ArtifactRepository(
        state, Scope("test", "test-0", "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"),
        index=state, seed=42, prompt_ids={prompt: prompt},
    )
    renders: list[str] = []

    def backend(request: httpx.Request) -> httpx.Response:
        renders.append(request.url.path)
        assert request.method == "POST"
        assert request.headers["X-Render-Purpose"] == "final"
        assert request.extensions["timeout"]["read"] == RENDER_REQUEST_TIMEOUT_SECONDS
        body = json.loads(request.content)
        assert body["source"] == SOURCE
        if request.url.path == "/render/grid":
            assert request.url.params["lighting"] == "neutral"
            if render_error == "grid_size":
                return httpx.Response(200, content=PNG)
            if render_error == "grid_truncated":
                return httpx.Response(200, content=GRID[:100])
            return httpx.Response(200, content=GRID)
        assert request.url.path == "/render/duel"
        pixels = base64.b64decode(body["reference"], validate=True)
        target = Image.frombytes("RGB", (96, 96), pixels)
        assert target.getpixel((0, 48)) == (255, 255, 255)
        assert target.getpixel((95, 23)) == target.getpixel((95, 72)) == (255, 255, 255)
        assert target.getpixel((95, 24)) == target.getpixel((95, 71)) == (0, 0, 255)
        if isinstance(render_error, int):
            return httpx.Response(render_error, json={"error": "validation_failed", "failures": []})
        frames = DUEL_FRAMES.copy()
        if render_error == "missing":
            frames.pop()
        if render_error == "size":
            frames[0] = base64.b64encode(PNG).decode()
        return httpx.Response(200, json={"count": 6, "images": frames})

    original_client = httpx.AsyncClient

    def render_client(*, timeout: httpx.Timeout, trust_env: bool, headers: dict[str, str]) -> httpx.AsyncClient:
        return original_client(
            timeout=timeout, trust_env=trust_env, headers=headers, transport=httpx.MockTransport(backend),
        )

    monkeypatch.setattr("witness_pod.results.httpx.AsyncClient", render_client)
    saver = ResultSaver(store, "http://renderer")
    if render_error == 422:
        with pytest.raises(RenderRejected):
            asyncio.run(saver.save(prompt, SOURCE, image))
        saved = store.result(prompt)
        assert saved and saved.failure_reason == "render_rejected" and saved.views is None
        return
    if render_error is not None:
        with pytest.raises(AuthRejected if render_error == 504 else RuntimeError) as failure:
            asyncio.run(saver.save(prompt, SOURCE, image))
        if isinstance(failure.value, AuthRejected):
            assert failure.value.status == 504
        assert store.result(prompt) is None
        return

    result = asyncio.run(saver.save(prompt, SOURCE, image))
    assert result.failure_reason is None and result.views == store.prefix(prompt)
    sheet = Image.new("RGB", (1080, 720))
    for index, color in enumerate(DUEL_COLORS):
        x, y = index % 3 * 360, index // 3 * 360
        sheet.paste(color, (x, y, x + 360, y + 360))
    output = BytesIO()
    sheet.save(output, format="WEBP", quality=95, method=3)
    assert renders == ["/render/grid", "/render/duel"]
    assert {key: state.get(key) for key in state.keys(f"{result.views}/")} == {
        f"{result.views}/grid.png": GRID,
        f"{result.views}/view.webp": output.getvalue(),
    }
    assert store.result(prompt) == result
    assert state.get(str(result.js)) == SOURCE.encode()


def test_final_checkpoint_resumes_after_round_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from miner_reference.submissions import run_and_save

    generated: list[str] = []

    def generate() -> str:
        generated.append(SOURCE)
        return SOURCE

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                first_renders = await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    first = await asyncio.to_thread(
                        run_and_save, generate, renderer, tmp_path / "final.json",
                    )
                    fixture.scope = Scope(fixture.scope.deployment, "test-1", fixture.scope.hotkey)
                    fixture.gateway.round = fixture.scope.round
                    witness._gateway._direct = None
                    await witness._gateway.ensure_pod()
                    next_renders = await enable(fixture)
                    saved = await asyncio.to_thread(
                        run_and_save, generate, renderer, tmp_path / "final.json",
                    )
                    assert first["js"] != saved["js"]
                    assert await asyncio.to_thread(renderer.get_submission) == saved
                store = fixture.services[-1].artifacts
                assert store is not None
                assert fixture.state.get(str(saved["js"])) == SOURCE.encode() and fixture.paid == 0
                assert first_renders == next_renders == [SOURCE]
                assert generated == [SOURCE]

    asyncio.run(scenario())


@pytest.mark.parametrize(("recover", "entrypoint"), [(False, "main"), (False, "batch"), (True, "main")])
@pytest.mark.parametrize("subscription", [False, True])
def test_reference_miner_completes_authenticated_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
    recover: bool,
    subscription: bool,
) -> None:
    from main import generate
    from miner_reference.submissions import run_and_save
    from miner_runtime import batch
    from miner_runtime.runner import _AsyncCaptureSource, run_generation
    from renderer_client import RendererClient
    from test_recording import PRICING
    from witness_client import AsyncWitnessClient
    from witness_client.calls import canonical

    pricing = json.loads(PRICING)
    pricing["calls_per_prompt"] = 10
    rate = pricing["models"]["fixture"]
    pricing["models"] = {name: rate for name in ("gpt-6-astra", "gpt-6.1-sol")}
    monkeypatch.setattr("test_service.PRICING", canonical(pricing))
    if subscription:
        monkeypatch.setattr(
            "witness_client.request.subscription_credentials", lambda *_: ("fixture-" + "a" * 80, "c" * 32),
        )

    def answer(body: bytes, number: int) -> str:
        if json.loads(body).get("text", {}).get("format", {}).get("type") == "json_schema":
            return json.dumps({"winner": "A", "reason": "closest shape", "improvements": "refine proportions"})
        return SOURCE + f"\n// candidate {number}"

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        fixture.image, fixture.response_text = PNG, answer
        if recover:
            fixture.failures = ["lost"]
        lost = False

        def make_witness(config: object = None, **kwargs: object) -> AsyncWitnessClient:
            witness = fixture.client(subscription=subscription)
            original = witness._gateway.send

            async def send(request: httpx.Request) -> httpx.Response:
                nonlocal lost
                response = await original(request)
                if (
                    recover and not lost and request.method == "POST"
                    and request.url.path == "/v1/submissions" and response.is_success
                ):
                    lost = True
                    await response.aclose()
                    raise httpx.ReadError("Lost final-save acknowledgement", request=request)
                return response

            monkeypatch.setattr(witness._gateway, "send", send)
            return witness

        monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
        monkeypatch.setattr(batch, "Wallet", lambda **kwargs: SimpleNamespace(hotkey=fixture.key))
        monkeypatch.setattr(batch, "AsyncWitnessClient", make_witness)
        config = tmp_path / "witness.json"
        config.write_text("{}")
        async with fixture.running():
            async with make_witness() as witness:
                await witness._gateway.ensure_pod()
                rendered = await enable(fixture)
                captures = _AsyncCaptureSource(witness, asyncio.get_running_loop())
                with (
                    RendererClient(
                        "https://witness.internal/v1", renderer_id=IMAGE,
                        transport=captures.renderer_transport(),
                    ) as renderer,
                    client(fixture, captures.renderer_transport()) as submissions,
                ):
                    checkpoint = tmp_path / "private/final.json"

                    async def read_saved(http: httpx.AsyncClient) -> set[str]:
                        store = fixture.services[-1].artifacts
                        assert store is not None

                        def cdn_response(request: httpx.Request) -> httpx.Response:
                            saved = fixture.state.load(request.url.path.lstrip("/"))
                            return httpx.Response(404) if saved is None else httpx.Response(200, content=saved.data)

                        async with httpx.AsyncClient(transport=httpx.MockTransport(cdn_response)) as cdn:
                            return await read_completed_prompts(cdn, url=f"https://cdn.test/{store.index_key}")

                    async def run() -> object:
                        if entrypoint == "batch":
                            return await batch.run(
                                generate, {hashlib.sha256(fixture.image).hexdigest(): fixture.image}, 42,
                                witness_config=config, read_saved=read_saved, attempts=1, api=not subscription,
                            )
                        return await asyncio.to_thread(
                            run_and_save,
                            lambda: run_generation(generate, fixture.image, 42, captures, renderer),
                            submissions, checkpoint,
                        )

                    if recover:
                        with pytest.raises(RenderUnavailable):
                            await run()
                        assert lost and fixture.paid == 7
                    await run()
                    saved = await asyncio.to_thread(submissions.get_submission)
                    output = fixture.state.get(str(saved["js"]))
                    assert output is not None
                    if entrypoint == "main":
                        assert output == json.loads(checkpoint.read_bytes())["output"].encode()
                    assert saved["failure_reason"] is None
                    assert fixture.state.get(str(saved["views"]) + "/view.webp")
                    await run()
                    assert fixture.paid == 7 and len(rendered) == 6

    asyncio.run(scenario())


def test_none_is_saved_as_a_generation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    result = await asyncio.to_thread(renderer.save_final, None)
                    assert result == {"js": None, "views": None, "failure_reason": "generation_failed", "size": 0}
                    assert await asyncio.to_thread(renderer.get_submission) == result

    asyncio.run(scenario())


@pytest.mark.parametrize("output", [SOURCE, None])
def test_lost_final_acknowledgement_retries_saving_without_generating_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str | None
) -> None:
    from miner_reference.submissions import run_and_save

    generated: list[str | None] = []

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                rendered = await enable(fixture)
                inner = fixture.renderer_transport(witness)
                lost = False

                def deliver(request: httpx.Request) -> httpx.Response:
                    nonlocal lost
                    response = inner.handle_request(request)
                    if request.url.path == "/v1/submissions" and response.is_success and not lost:
                        lost = True
                        response.close()
                        raise httpx.ReadError("Lost final-save acknowledgement", request=request)
                    return response

                def generate() -> str | None:
                    generated.append(output)
                    return output

                with client(fixture, httpx.MockTransport(deliver)) as renderer:
                    checkpoint = tmp_path / "private/final.json"
                    with pytest.raises(RenderUnavailable, match="transport"):
                        await asyncio.to_thread(run_and_save, generate, renderer, checkpoint)
                    fixture.services[-1].round_end = 0
                    result = await asyncio.to_thread(run_and_save, generate, renderer, checkpoint)
                    if output is not None:
                        assert fixture.state.get(str(result["js"])) == output.encode()
                    else:
                        assert result["failure_reason"] == "generation_failed"
                assert generated == [output] and fixture.paid == 0
                assert rendered == ([] if output is None else [output])

    asyncio.run(scenario())


def test_rejected_source_reports_an_error_and_keeps_the_saved_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    with pytest.raises(RenderRejected):
                        await asyncio.to_thread(renderer.save_final, "invalid")
                    rejected = await asyncio.to_thread(renderer.get_submission)
                    assert rejected["failure_reason"] == "render_rejected" and rejected["views"] is None
                    assert fixture.state.get(str(rejected["js"])) == b"invalid"
                    assert await asyncio.to_thread(renderer.save_final, "invalid") == rejected
                    with pytest.raises(ArtifactUnavailable) as conflict:
                        await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert conflict.value.status == 409
                    assert await asyncio.to_thread(renderer.get_submission) == rejected

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "first,second", [(SOURCE, SOURCE + "\n// other"), (SOURCE, None), (None, SOURCE)]
)
def test_saved_final_output_cannot_be_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str | None,
    second: str | None,
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    saved = await asyncio.to_thread(renderer.save_final, first)
                    with pytest.raises(ArtifactUnavailable) as conflict:
                        await asyncio.to_thread(renderer.save_final, second)
                    assert conflict.value.status == 409
                    assert await asyncio.to_thread(renderer.get_submission) == saved
                    if first is not None:
                        assert fixture.state.get(str(saved["js"])) == first.encode()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "suffix", [".js", "/grid.png", "/view.webp", ".json"]
)
def test_failed_final_save_is_retryable_and_not_reported_as_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    original = fixture.state.put
                    original_save = fixture.state.save
                    prompt = hashlib.sha256(fixture.image).hexdigest()

                    def fail_index(key: str, data: bytes, expected: str | None) -> Snapshot:
                        if (
                            suffix == ".json"
                            and key.endswith("/submitted.json")
                            and prompt in GenerationsAdapter.validate_json(data)
                        ):
                            raise OSError("Storage unavailable")
                        return original_save(key, data, expected)

                    def fail(key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
                        if key.endswith(suffix):
                            raise OSError("Storage unavailable")
                        original(key, data, content_type)

                    monkeypatch.setattr(fixture.state, "put", fail)
                    monkeypatch.setattr(fixture.state, "save", fail_index)
                    with pytest.raises(ArtifactUnavailable) as error:
                        await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert error.value.status == 503
                    with pytest.raises(ArtifactUnavailable) as missing:
                        await asyncio.to_thread(renderer.get_submission)
                    assert missing.value.status == 404
                    monkeypatch.setattr(fixture.state, "put", original)
                    monkeypatch.setattr(fixture.state, "save", original_save)
                    result = await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert fixture.state.get(str(result["js"])) == SOURCE.encode()
                    assert fixture.state.get(f"{result['views']}/grid.png") == GRID
                    assert fixture.state.get(f"{result['views']}/view.webp")

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [503, 504])
def test_render_failure_is_returned_for_the_miner_to_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture, fail_first_render=True, failure_status=status)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    with pytest.raises(ArtifactUnavailable) as failed:
                        await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert failed.value.status == status
                    assert failed.value.code == ("render_timeout" if status == 504 else "witness_unavailable")
                    with pytest.raises(ArtifactUnavailable) as pending:
                        await asyncio.to_thread(renderer.get_submission)
                    assert pending.value.status == 404
                    result = await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert result["failure_reason"] is None and result["views"]

    asyncio.run(scenario())


def test_concurrent_result_index_updates_preserve_each_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    state = MemoryState()
    scope = Scope("test", "test-0", "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty")
    prompts = ("a" * 64, "b" * 64)

    def repository() -> ArtifactRepository:
        return ArtifactRepository(
            state, scope, index=state, seed=42,
            prompt_ids={prompt: prompt for prompt in prompts},
        )

    first, second = repository(), repository()
    barrier, loads = threading.Barrier(2), count()
    original = state.load

    def load(key: str) -> Snapshot | None:
        saved = original(key)
        if key == first.index_key and next(loads) < 2:
            barrier.wait(timeout=5)
        return saved

    monkeypatch.setattr(state, "load", load)
    results = [
        GenerationResult(js=store.prefix(prompt) + ".js", views=store.prefix(prompt), size=10)
        for store, prompt in zip((first, second), prompts, strict=True)
    ]

    async def publish() -> None:
        await asyncio.gather(
            asyncio.to_thread(first.update_result, prompts[0], results[0]),
            asyncio.to_thread(second.update_result, prompts[1], results[1]),
        )

    asyncio.run(publish())
    assert first.result(prompts[0]) == results[0]
    assert second.result(prompts[1]) == results[1]


@pytest.mark.parametrize("case", ["queued", "queue_full"])
def test_final_saves_complete_without_generating_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from miner_reference.submissions import run_and_save

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        started, release, retryable = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        generated: list[str] = []
        statuses: list[int] = []
        errors: list[str] = []
        if case == "queue_full":
            monkeypatch.setattr("witness_pod.direct.SAVE_QUEUE_CAPACITY", 1)

        def generate(source: str) -> str:
            generated.append(source)
            return source

        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                rendered = await enable(fixture, duel_wait=(started, release))
                store = fixture.services[-1].artifacts
                assert store is not None
                images = [fixture.image, b"second prompt", b"third prompt"]
                sources = [SOURCE, SOURCE + "\n// second", SOURCE + "\n// third"]
                prompts = [hashlib.sha256(image).hexdigest() for image in images]
                store.prompt_ids.update({prompt: prompt for prompt in prompts})
                arrived = {prompt: asyncio.Event() for prompt in prompts[1:]}
                original_require = store.require

                def require(generation: SubmissionContext) -> None:
                    original_require(generation)
                    if generation.prompt_sha256 in arrived:
                        arrived[generation.prompt_sha256].set()

                monkeypatch.setattr(store, "require", require)
                inner = fixture.renderer_transport(witness)

                def deliver(request: httpx.Request) -> httpx.Response:
                    response = inner.handle_request(request)
                    if request.url.path == "/v1/submissions":
                        statuses.append(response.status_code)
                        if response.status_code == 503:
                            errors.append(str(response.json()["error"]))
                            loop.call_soon_threadsafe(retryable.set)
                            loop.call_soon_threadsafe(release.set)
                    return response

                with ExitStack() as clients:
                    renderers = [clients.enter_context(client(
                        fixture, httpx.MockTransport(deliver), prompt_image=image, timeout=5,
                    )) for image in images]
                    pending = []
                    try:
                        for index, renderer in enumerate(renderers):
                            pending.append(asyncio.create_task(asyncio.to_thread(
                                run_and_save, partial(generate, sources[index]), renderer,
                                tmp_path / str(index) / "final.json",
                            )))
                            event = started if index == 0 else arrived[prompts[index]]
                            await asyncio.wait_for(event.wait(), 5)
                        if case == "queue_full":
                            await asyncio.wait_for(retryable.wait(), 2)
                        else:
                            assert rendered == [SOURCE]
                    finally:
                        release.set()
                        results = await asyncio.gather(*pending)
                    for source, result in zip(sources, results, strict=True):
                        assert fixture.state.get(str(result["js"])) == source.encode()
                        assert result["failure_reason"] is None
                    assert generated == sources
                    if case == "queue_full":
                        assert sorted(rendered) == sorted(sources)
                        assert statuses.count(200) == 3 and set(statuses) == {200, 503}
                        assert errors and set(errors) == {"save_" + case}
                    else:
                        assert rendered == sources
                        assert statuses == [200, 200, 200]
                    assert fixture.paid == 0

    asyncio.run(scenario())


def test_final_save_queue_accepts_256_waiting_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        prompts = [hashlib.sha256(f"prompt-{index}".encode()).hexdigest() for index in range(258)]
        started, release, arrived = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture, prompt_ids={prompt: f"official-{i}" for i, prompt in enumerate(prompts)})
                service = fixture.services[-1]
                store, saver = service.artifacts, service.result_saver
                assert store is not None and saver is not None
                original_require, original_save = store.require, saver.save
                seen: set[str] = set()
                active = peak = 0

                def require(generation: SubmissionContext) -> None:
                    original_require(generation)
                    seen.add(generation.prompt_sha256)
                    if len(seen) == 257:
                        arrived.set()

                async def save(prompt: str, source: str | None, image: bytes | None) -> GenerationResult:
                    nonlocal active, peak
                    active += 1
                    peak = max(peak, active)
                    try:
                        if prompt == prompts[0]:
                            started.set()
                            await release.wait()
                        return await original_save(prompt, source, image)
                    finally:
                        active -= 1

                def request(prompt: str) -> web.Request:
                    value = make_mocked_request("POST", "/v1/submissions")
                    value._read_bytes = json.dumps({"generation": {"prompt_sha256": prompt}, "source": None}).encode()
                    return value

                monkeypatch.setattr(store, "require", require)
                monkeypatch.setattr(saver, "save", save)
                pending = [asyncio.create_task(service.save_choice(request(prompts[0])))]
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    pending.extend(
                        asyncio.create_task(service.save_choice(request(prompt))) for prompt in prompts[1:257]
                    )
                    await asyncio.wait_for(arrived.wait(), 5)
                    with pytest.raises(AuthRejected) as overflow:
                        await service.save_choice(request(prompts[257]))
                    assert (str(overflow.value), overflow.value.status) == ("save_queue_full", 503)
                finally:
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 30)
                assert sum(isinstance(result, web.Response) and result.status == 200 for result in results) == 257
                assert len(store.results()) == 257
                assert peak == 1 and fixture.paid == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure", ["full", "round_closed", "not_selected", "first_save"]
)
def test_save_queue_limits_and_failures_release_the_next_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        started, release, arrived = asyncio.Event(), asyncio.Event(), asyncio.Event()
        other_image, other_source = b"another prompt", SOURCE + "\n// other"
        prompt = hashlib.sha256(other_image).hexdigest()
        monkeypatch.setattr("witness_pod.direct.SAVE_QUEUE_CAPACITY", 1, raising=False)

        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                rendered = await enable(
                    fixture, duel_wait=(started, release), fail_first_duel=failure == "first_save"
                )
                service, runtime = fixture.services[-1], fixture.runtimes[-1]
                store = service.artifacts
                assert store is not None
                store.prompt_ids[prompt] = prompt
                original_require = store.require

                def require(generation: SubmissionContext) -> None:
                    original_require(generation)
                    if generation.prompt_sha256 == prompt:
                        arrived.set()

                monkeypatch.setattr(store, "require", require)
                with (
                    client(fixture, fixture.renderer_transport(witness)) as first,
                    client(
                        fixture,
                        fixture.renderer_transport(witness),
                        prompt_image=other_image,
                        timeout=5,
                    ) as second,
                ):
                    pending = asyncio.create_task(asyncio.to_thread(first.save_final, SOURCE))
                    other = None
                    with monkeypatch.context() as admission:
                        try:
                            await asyncio.wait_for(started.wait(), 5)
                            other = asyncio.create_task(asyncio.to_thread(second.save_final, other_source))
                            await asyncio.wait_for(arrived.wait(), 5)
                            if failure == "full":
                                with (
                                    client(
                                        fixture,
                                        fixture.renderer_transport(witness),
                                        prompt_image=other_image,
                                        timeout=1,
                                    ) as overflow,
                                    pytest.raises(ArtifactUnavailable) as full,
                                ):
                                    await asyncio.to_thread(overflow.save_final, other_source)
                                assert (full.value.status, full.value.code) == (503, "save_queue_full")
                            elif failure == "round_closed":
                                admission.setattr(service, "round_end", 0)
                            elif failure == "not_selected":
                                admission.setattr(runtime, "selected", lambda: False)
                            assert rendered == [SOURCE]
                        finally:
                            release.set()
                            first_result = (await asyncio.gather(pending, return_exceptions=True))[0]
                            other_result = (
                                (await asyncio.gather(other, return_exceptions=True))[0] if other is not None else None
                            )
                        if failure == "first_save":
                            assert isinstance(first_result, ArtifactUnavailable) and first_result.status == 503
                        else:
                            assert isinstance(first_result, dict) and first_result["failure_reason"] is None
                        errors = {
                            "round_closed": (403, "round_closed"),
                            "not_selected": (409, "pod_not_selected"),
                        }
                        if failure in errors:
                            assert isinstance(other_result, ArtifactUnavailable)
                            assert (other_result.status, other_result.code) == errors[failure]
                            assert store.result(prompt) is None
                        else:
                            assert isinstance(other_result, dict) and other_result["failure_reason"] is None
                    replacement_rendered: list[str] = []
                    if failure == "not_selected":
                        await witness._gateway.ensure_pod()
                        replacement_rendered = await enable(fixture, prompt_ids=store.prompt_ids)
                    recovered = await asyncio.to_thread(second.save_final, other_source)
                    assert fixture.state.get(str(recovered["js"])) == other_source.encode()
                    assert rendered + replacement_rendered == [SOURCE, other_source] and fixture.paid == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("status,code,elapsed", [
    (429, "save_in_progress", 2.5), (503, "save_queue_full", 2.5), (503, "save_queue_wait_timeout", 2.5),
    (429, "rate_limited", 0.25), (401, "invalid_signature", 0.25), (403, "round_closed", 0.25),
    (409, "recording_conflict", 0.25), (503, "save_in_progress", 0.25),
])
def test_final_save_transient_retry_is_bounded_and_preserves_the_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, code: str, elapsed: float,
) -> None:
    from miner_reference.submissions import run_and_save

    now = [0.0]
    failing = True
    generated: list[str] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(
        "renderer_client.artifacts.time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep), raising=False,
    )

    def deliver(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/artifacts/context":
            return httpx.Response(200, json={"submission_commit": COMMIT})
        if failing:
            now[0] += 0.25
            return httpx.Response(status, json={"error": code})
        return httpx.Response(200, json={"submission": {"js": "saved.js"}})

    def generate() -> str:
        generated.append(SOURCE)
        return SOURCE

    with ArtifactClient(
        "https://witness.internal", renderer_id=IMAGE, prompt_sha256=hashlib.sha256(PNG).hexdigest(),
        prompt_image=PNG, seed=42, transport=httpx.MockTransport(deliver), timeout=2.5,
    ) as renderer:
        checkpoint = tmp_path / "private/final.json"
        with pytest.raises(ArtifactUnavailable) as unavailable:
            run_and_save(generate, renderer, checkpoint)
        assert (unavailable.value.status, unavailable.value.code) == (status, code)
        assert now[0] == elapsed
        failing = False
        assert run_and_save(generate, renderer, checkpoint) == {"js": "saved.js"}
        assert generated == [SOURCE]


def test_new_final_saves_require_an_open_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                fixture.services[-1].round_end = 0
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    with pytest.raises(ArtifactUnavailable) as closed:
                        await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert closed.value.status == 403

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["seed", "prompt_sha256"])
def test_final_saving_requires_the_admitted_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    renderer.generation[field] = {"seed": 43, "prompt_sha256": "d" * 64}[field]
                    with pytest.raises(ArtifactUnavailable) as rejected:
                        await asyncio.to_thread(renderer.save_final, None)
                    assert rejected.value.status in (400, 403, 409)

    asyncio.run(scenario())


def test_final_save_rejects_prompt_bytes_from_another_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                await enable(fixture)
                with client(fixture, fixture.renderer_transport(witness)) as renderer:
                    renderer.prompt_image = base64.b64encode(b"another prompt").decode()
                    with pytest.raises(ArtifactUnavailable) as rejected:
                        await asyncio.to_thread(renderer.save_final, SOURCE)
                    assert rejected.value.status == 400

    asyncio.run(scenario())


def test_runner_requires_a_private_checkpoint_directory(tmp_path: Path) -> None:
    from miner_reference.submissions import run_and_save

    generated: list[str] = []

    def generate() -> str:
        generated.append(SOURCE)
        return SOURCE

    tmp_path.chmod(0o755)
    try:
        with (
            ArtifactClient(
                "https://witness.internal",
                renderer_id=IMAGE,
                prompt_sha256=hashlib.sha256(b"prompt").hexdigest(),
                prompt_image=b"prompt",
                seed=42,
            ) as renderer,
            pytest.raises(ValueError, match="must be private"),
        ):
            run_and_save(generate, renderer, tmp_path / "final.json")
        assert not generated
    finally:
        tmp_path.chmod(0o700)


def test_assigned_miner_saves_and_recovers_official_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        empty_image = b"frozen empty prompt"
        digest, empty_digest = (hashlib.sha256(image).hexdigest() for image in (fixture.image, empty_image))
        seed = 987654321
        prompt_ids = {digest: "official-chair", empty_digest: "official-empty"}
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                rendered = await enable(
                    fixture, prompt_ids=prompt_ids,
                )
                store = fixture.services[-1].artifacts
                assert store is not None
                store.seed = seed
                with client(fixture, fixture.renderer_transport(witness)) as legacy:
                    assert await asyncio.to_thread(legacy.load_context) == {"submission_commit": None}
                async with httpx.AsyncClient(
                    base_url="https://witness.internal",
                    transport=witness.renderer_transport(),
                ) as http:
                    saved = await http.post(
                        "/v1/submissions",
                        json={
                            "generation": {"prompt_sha256": digest},
                            "source": SOURCE,
                            "prompt_image": base64.b64encode(fixture.image).decode(),
                        },
                    )
                    empty = await http.post(
                        "/v1/submissions",
                        json={
                            "generation": {"prompt_sha256": empty_digest},
                            "source": None,
                        },
                    )
                assert saved.status_code == empty.status_code == 200
                expected = {"official-chair": saved.json()["submission"], "official-empty": empty.json()["submission"]}
                assert str(expected["official-chair"]["js"]).endswith("/official-chair.js")
                assert expected["official-empty"]["failure_reason"] == "generation_failed"
                assert fixture.state.get(str(expected["official-chair"]["js"])) == SOURCE.encode()
                for scope in (
                    Scope(store.scope.deployment, "another-round", store.scope.hotkey),
                    Scope(store.scope.deployment, store.scope.round, "5" * 48),
                ):
                    foreign = ArtifactRepository(fixture.state, scope, index=fixture.state, seed=seed,
                                                 prompt_ids=prompt_ids)
                    foreign.update_result(digest, GenerationResult(failure_reason="generation_failed"))
            shutil.rmtree(tmp_path / "client", ignore_errors=True)
            fixture.services[-1].round_end = 0
            async with fixture.client("fresh-client") as resumed:
                recovered = await resumed._gateway._request_once("GET", "/v1/submissions")
                assert json.loads(recovered or b"null") == {"submissions": expected}
            assert rendered == [SOURCE] and fixture.paid == 0 and fixture.provider.creates == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("source", [SOURCE, None])
def test_hash_keyed_results_recover_official_ids_and_keep_artifact_pointers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:

    async def scenario() -> None:
        fixture = Harness(tmp_path, monkeypatch)
        async with fixture.running():
            async with fixture.client() as witness:
                await witness._gateway.ensure_pod()
                digest = hashlib.sha256(fixture.image).hexdigest()
                rendered = await enable(fixture, prompt_ids={digest: "official-chair"})
                store = fixture.services[-1].artifacts
                assert store is not None
                previous = GenerationResult(failure_reason="generation_failed")
                if source is not None:
                    root = f"rounds/{store.scope.round}/{store.scope.hotkey}/submitted/{digest}"
                    previous = GenerationResult(js=root + ".js", views=root, size=len(source.encode()))
                    fixture.state.put(root + ".js", source.encode())
                    fixture.state.put(root + "/grid.png", PNG)
                fixture.state.put(store.index_key, GenerationsAdapter.dump_json({digest: previous}))
                fixture.services[-1].round_end = 0
                recovered = await witness._gateway._request_once("GET", "/v1/submissions")
                assert json.loads(recovered or b"null") == {"submissions": {"official-chair": previous.model_dump()}}
                with client(fixture, fixture.renderer_transport(witness)) as legacy:
                    assert await asyncio.to_thread(legacy.get_submission) == previous.model_dump()
                    assert await asyncio.to_thread(legacy.save_final, source) == previous.model_dump()
                assert GenerationsAdapter.validate_json(fixture.state.get(store.index_key) or b"{}") == {
                    "official-chair": previous,
                }
                if previous.js is not None:
                    assert fixture.state.get(previous.js) == SOURCE.encode()
                    assert fixture.state.get(str(previous.views) + "/grid.png") == PNG
                assert rendered == [] and fixture.paid == 0

    asyncio.run(scenario())


def test_identifying_saved_results_preserves_a_concurrent_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    state = MemoryState()
    scope = Scope("test", "test-0", "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty")
    first_hash, second_hash = "a" * 64, "b" * 64
    store = ArtifactRepository(state, scope, index=state, seed=42,
                               prompt_ids={first_hash: "official-chair", second_hash: "official-empty"})
    first = GenerationResult(js="existing.js", views="existing", size=10)
    second = GenerationResult(failure_reason="generation_failed")
    state.put(store.index_key, GenerationsAdapter.dump_json({first_hash: first}))
    original = state.save
    submitted = False

    def save(key: str, data: bytes, expected: str | None) -> Snapshot:
        nonlocal submitted
        if not submitted:
            submitted = True
            original(key, GenerationsAdapter.dump_json({first_hash: first, "official-empty": second}), expected)
        return original(key, data, expected)

    monkeypatch.setattr(state, "save", save)
    expected = {"official-chair": first, "official-empty": second}
    assert store.results() == expected
    assert GenerationsAdapter.validate_json(state.get(store.index_key) or b"{}") == expected
