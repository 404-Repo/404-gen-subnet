"""Verify and stage source retained by the competition's source-copy workflow."""

import asyncio
import hashlib
import os
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import quote

import aiofiles
import httpx
from pydantic import BaseModel, Field
from subnet_common.competition.submissions import MinerSubmission


ARCHIVE_ORIGIN = "https://archive.subnet404.xyz"
CHUNK_SIZE = 1024 * 1024
MANIFEST_LIMIT = 64 * 1024


class ArchivedZip(BaseModel):
    bucket: Literal["miner-repo-archive"]
    key: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0)
    format: Literal["zip"]


class SourceArchiveManifest(BaseModel):
    schema_version: Literal[2]
    round_number: int
    round: str
    hotkey: str
    repo: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    git_tree: str = Field(pattern=r"^[0-9a-f]{40}$")
    entrypoint: Literal["main.py"]
    source: ArchivedZip


async def read_manifest(http: httpx.AsyncClient, key: str) -> SourceArchiveManifest:
    async with http.stream("GET", f"{ARCHIVE_ORIGIN}/{quote(key)}") as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=MANIFEST_LIMIT + 1):
            data.extend(chunk)
            if len(data) > MANIFEST_LIMIT:
                raise ValueError("Retained source manifest exceeds the size limit")
    return SourceArchiveManifest.model_validate_json(data)


async def download_archive(http: httpx.AsyncClient, bundle: ArchivedZip, path: Path) -> None:
    digest = hashlib.sha256()
    size = 0
    async with http.stream("GET", f"{ARCHIVE_ORIGIN}/{quote(bundle.key)}") as response:
        response.raise_for_status()
        async with aiofiles.open(path, "xb") as output:
            async for chunk in response.aiter_bytes(chunk_size=CHUNK_SIZE):
                size += len(chunk)
                if size > bundle.size_bytes:
                    raise ValueError("Retained source ZIP size differs from the manifest")
                digest.update(chunk)
                await output.write(chunk)
    if size != bundle.size_bytes:
        raise ValueError("Retained source ZIP size differs from the manifest")
    if digest.hexdigest() != bundle.sha256:
        raise ValueError("Retained source ZIP SHA-256 differs from the manifest")


def git_tree(directory: Path) -> bytes:
    """Compute the Git tree object name from the staged paths, modes and bytes."""
    entries = []
    for path in directory.iterdir():
        name = os.fsencode(path.name)
        if path.is_dir():
            entries.append((name + b"/", b"40000 " + name + b"\x00" + git_tree(path)))
        else:
            info = path.stat()
            mode = b"100755" if info.st_mode & 0o111 else b"100644"
            blob = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
            with path.open("rb") as file:
                while chunk := file.read(CHUNK_SIZE):
                    blob.update(chunk)
            entries.append((name, mode + b" " + name + b"\x00" + blob.digest()))
    content = b"".join(record for _, record in sorted(entries))
    return hashlib.sha1(f"tree {len(content)}\0".encode() + content, usedforsecurity=False).digest()


def unpack_archive(archive: Path, directory: Path, manifest: SourceArchiveManifest) -> None:
    seen = set()
    with zipfile.ZipFile(archive) as source:
        if source.comment != manifest.commit.encode():
            raise ValueError("Retained source ZIP commit differs from the frozen submission")
        for member in source.infolist():
            # ZIP uses CP437 for unflagged names. Recover the original Git path bytes.
            encoding = "utf-8" if member.flag_bits & 0x800 else "cp437"
            name = os.fsdecode(member.orig_filename.encode(encoding)).removesuffix("/")
            path = PurePosixPath(name)
            mode = member.external_attr >> 16
            expected_type = stat.S_IFDIR if member.is_dir() else stat.S_IFREG
            if (
                not name
                or path.is_absolute()
                or path.as_posix() != name
                or ".." in path.parts
                or "\\" in name
                or "\0" in name
                or stat.S_IFMT(mode) not in (0, expected_type)
                or path in seen
            ):
                raise ValueError("Retained source ZIP contains an unsafe or duplicate entry")
            seen.add(path)
            target = directory / path
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(member) as content, target.open("xb") as output:
                shutil.copyfileobj(content, output)
            target.chmod(0o755 if mode & 0o111 else 0o644)
    if not (directory / manifest.entrypoint).is_file():
        raise ValueError("Retained source ZIP has no root main.py")
    if git_tree(directory).hex() != manifest.git_tree:
        raise ValueError("Retained source ZIP Git tree differs from the manifest")


async def prepare_archive_source(
    http: httpx.AsyncClient,
    *,
    round_num: int,
    hotkey: str,
    submission: MinerSubmission,
    destination: Path,
) -> SourceArchiveManifest:
    prefix = f"sources/v2/rounds/{round_num}/{hotkey}/{submission.repo}/{submission.commit}/"
    manifest = await read_manifest(http, prefix + "manifest.json")
    if (manifest.round_number, manifest.round, manifest.hotkey, manifest.repo, manifest.commit) != (
        round_num,
        submission.round,
        hotkey,
        submission.repo,
        submission.commit,
    ) or manifest.source.key != prefix + "source.zip":
        raise ValueError("Retained source manifest differs from the frozen submission")

    with TemporaryDirectory(prefix=".source-archive-", dir=destination.parent) as temporary:
        archive = Path(temporary) / "source.zip"
        source = Path(temporary) / "source"
        source.mkdir()
        await download_archive(http, manifest.source, archive)
        await asyncio.to_thread(unpack_archive, archive, source, manifest)
        source.rename(destination)
    return manifest
