"""Automatic source preparation with the competition's retained ZIP format."""

import asyncio
import io
import json
import os
import tarfile
from pathlib import Path

import httpx
import pytest
from replay_fixtures import SCOPE, mock_archive_http, retained_source_objects, retained_zip
from subnet_common.competition.submissions import MinerSubmission
from subnet_common.competition.validation import ValidationSource
from subnet_common.github import GitHubClient

from validation_worker.inputs import ValidationInputs
from validation_worker.preparation import SourceArchiveNotFound, prepare_source


@pytest.fixture
def inputs() -> ValidationInputs:
    return ValidationInputs(
        round_num=0,
        hotkey=SCOPE.hotkey,
        ref="a" * 40,
        submission=MinerSubmission(
            repo="owner/miner", commit="b" * 40, revealed_at_block=1, tie_breaker="0" * 128, round=SCOPE.round
        ),
        prompts=[],
        seed=42,
        generations={},
        witness_storage_prefix="",
    )


async def stage(
    inputs: ValidationInputs,
    archive_http: httpx.AsyncClient,
    output: Path,
    source_mode: ValidationSource,
    status: int = 200,
    archive: bytes = b"",
) -> Path:
    def handler(request: httpx.Request) -> httpx.Response:
        assert source_mode == "github", "Archive mode must not request the miner's GitHub source"
        assert request.method == "GET"
        assert request.url.path == f"/repos/{inputs.submission.repo}/tarball/{inputs.submission.commit}"
        return httpx.Response(status, content=archive)

    async with (
        httpx.AsyncClient(
            base_url="https://gh.test",
            headers={"Authorization": "Bearer fixture"},
            transport=httpx.MockTransport(handler),
        ) as http,
        archive_http,
    ):
        return await prepare_source(
            inputs, GitHubClient.with_client(http, "owner/competition"), archive_http, output, source_mode
        )


def test_archive_mode_stages_verified_source(inputs: ValidationInputs, tmp_path: Path) -> None:
    objects = retained_source_objects(inputs.round_num, inputs.hotkey, inputs.submission)
    archive_http, reads = mock_archive_http(objects)
    source = asyncio.run(stage(inputs, archive_http, tmp_path, "archive"))
    assert source == tmp_path / "source"
    assert (source / "main.py").is_file()
    assert (source / "assets/data.bin").read_bytes() == b"\x00fixture\xff\n"
    assert os.access(source / "assets/data.bin", os.X_OK)
    assert reads == list(objects)


def test_github_mode_stages_original_source(inputs: ValidationInputs, tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        source = b"# original source"
        member = tarfile.TarInfo("repo-commit/main.py")
        member.size = len(source)
        archive.addfile(member, io.BytesIO(source))
    archive_http, reads = mock_archive_http({})
    staged = asyncio.run(stage(inputs, archive_http, tmp_path, "github", archive=buffer.getvalue()))
    assert (staged / "main.py").read_bytes() == source
    assert not reads


@pytest.mark.parametrize("status", [403, 422, 503])
def test_unavailable_github_propagates_error(inputs: ValidationInputs, tmp_path: Path, status: int) -> None:
    archive_http, reads = mock_archive_http({})
    with pytest.raises(httpx.HTTPStatusError) as error:
        asyncio.run(stage(inputs, archive_http, tmp_path, "github", status))
    assert error.value.response.status_code == status
    assert not reads


def test_github_404_keeps_existing_failure(inputs: ValidationInputs, tmp_path: Path) -> None:
    archive_http, reads = mock_archive_http(retained_source_objects(inputs.round_num, inputs.hotkey, inputs.submission))
    with pytest.raises(SourceArchiveNotFound, match="GitHub returned 404"):
        asyncio.run(stage(inputs, archive_http, tmp_path, "github", 404))
    assert not reads
    assert not (tmp_path / "source").exists()


def test_missing_archive_propagates_error(inputs: ValidationInputs, tmp_path: Path) -> None:
    archive_http, reads = mock_archive_http({})
    with pytest.raises(httpx.HTTPStatusError) as error:
        asyncio.run(stage(inputs, archive_http, tmp_path, "archive"))
    assert error.value.response.status_code == 404
    assert len(reads) == 1 and reads[0].endswith("/manifest.json")
    assert not (tmp_path / "source").exists()


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("binding", "manifest differs"),
        ("size", "ZIP size differs"),
        ("digest", "ZIP SHA-256 differs"),
        ("commit", "ZIP commit differs"),
        ("missing_file", "ZIP Git tree differs"),
        ("unsafe_path", "unsafe or duplicate entry"),
    ],
)
def test_invalid_backup_is_not_staged(problem: str, message: str, inputs: ValidationInputs, tmp_path: Path) -> None:
    commit = "c" * 40 if problem == "commit" else inputs.submission.commit
    path = {"missing_file": None, "unsafe_path": "../escaped"}.get(problem, "assets/data.bin")
    objects = retained_source_objects(
        inputs.round_num, inputs.hotkey, inputs.submission, retained_zip(commit, data_path=path)
    )
    manifest_key = next(iter(objects))
    manifest = json.loads(objects[manifest_key])
    if problem == "binding":
        manifest["hotkey"] = "6" * 48
    elif problem == "size":
        manifest["source"]["size_bytes"] -= 1
    elif problem == "digest":
        manifest["source"]["sha256"] = "0" * 64
    objects[manifest_key] = json.dumps(manifest).encode()

    archive_http, reads = mock_archive_http(objects)
    with pytest.raises(ValueError, match=message):
        asyncio.run(stage(inputs, archive_http, tmp_path, "archive"))
    assert reads == ([manifest_key] if problem == "binding" else list(objects))
    assert not (tmp_path / "source").exists()
    assert not (tmp_path / "escaped").exists()
