#!/usr/bin/env python3
"""Move the apk version pins of a Dockerfile to what the Alpine index holds now.

  apk_pin_bump.py DOCKERFILE [--summary FILE] [--arch ARCH ...] [--index-dir DIR]

The Alpine release comes from the FROM line (ghcr.io/home-assistant/base:3.24 -> v3.24). Every
`name=version` token after `apk add` is looked up in the main and community indexes of each
architecture. A package missing from an index, or at different versions on two architectures, is an
error: the pin is never dropped or guessed. Exit 0 with the Dockerfile rewritten (or untouched), 1
on any error. FILE gets a markdown table of the moves, empty when nothing moved. With --index-dir
the indexes are read from DIR/<arch>/<repo>/APKINDEX.tar.gz instead of the mirror (tests).
"""

import argparse
import io
import re
import sys
import tarfile
import urllib.request
from pathlib import Path

MIRROR = "https://dl-cdn.alpinelinux.org/alpine"
REPOS = ("main", "community")
ARCHES = ("x86_64", "aarch64")
FROM_RE = re.compile(r"^FROM\s+\S*base:(\d+\.\d+)", re.MULTILINE)
APK_ADD_RE = re.compile(r"(apk add\b)([^&\\\n]*)")
PIN_RE = re.compile(r"(?<![\w.+-])([a-z0-9][\w.+-]*)=(\S+)")


class BumpError(Exception):
    pass


def parse_index(text: str) -> dict[str, set[str]]:
    """Package name to the versions an APKINDEX text lists (blocks of P: and V: lines)."""
    versions: dict[str, set[str]] = {}
    for block in text.split("\n\n"):
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        if "P" in fields and "V" in fields:
            versions.setdefault(fields["P"], set()).add(fields["V"])
    return versions


def read_tar(data: bytes) -> str:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        member = tar.extractfile("APKINDEX")
        if member is None:
            raise BumpError("APKINDEX.tar.gz holds no APKINDEX")
        return member.read().decode()


def fetch_index(release: str, arch: str, index_dir: Path | None) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {}
    for repo in REPOS:
        if index_dir is not None:
            path = index_dir / arch / repo / "APKINDEX.tar.gz"
            data = path.read_bytes() if path.exists() else None
        else:
            url = f"{MIRROR}/v{release}/{repo}/{arch}/APKINDEX.tar.gz"
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
        if data is None:
            continue
        for name, found in parse_index(read_tar(data)).items():
            merged.setdefault(name, set()).update(found)
    return merged


def current_version(name: str, indexes: dict[str, dict[str, set[str]]]) -> str:
    """The one version every architecture lists for name."""
    per_arch = {arch: index.get(name, set()) for arch, index in indexes.items()}
    for arch, found in per_arch.items():
        if not found:
            raise BumpError(f"{name} is not in the {arch} index")
        if len(found) > 1:
            raise BumpError(f"{name} has several versions in the {arch} index: {sorted(found)}")
    distinct = {next(iter(found)) for found in per_arch.values()}
    if len(distinct) > 1:
        raise BumpError(f"{name} differs between architectures: {per_arch}")
    return distinct.pop()


def rewrite(text: str, indexes: dict[str, dict[str, set[str]]]) -> tuple[str, list[tuple[str, str, str]]]:
    """The Dockerfile text with each apk pin at its current version, and the (name, old, new) moves."""
    moves: list[tuple[str, str, str]] = []
    seen = 0

    def fix_pin(match: re.Match[str]) -> str:
        nonlocal seen
        seen += 1
        name, old = match.group(1), match.group(2)
        new = current_version(name, indexes)
        if new != old:
            moves.append((name, old, new))
        return f"{name}={new}"

    new_text = APK_ADD_RE.sub(lambda m: m.group(1) + PIN_RE.sub(fix_pin, m.group(2)), text)
    if not seen:
        raise BumpError("no name=version pin after apk add")
    return new_text, moves


def alpine_architecture(value: str) -> str:
    if re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", value) is None:
        raise argparse.ArgumentTypeError("expected an Alpine architecture name")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dockerfile", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--arch", action="append", type=alpine_architecture)
    parser.add_argument("--index-dir", type=Path)
    args = parser.parse_args()
    try:
        text = args.dockerfile.read_text()
        match = FROM_RE.search(text)
        if not match:
            raise BumpError("no FROM line naming base:<release>")
        indexes = {arch: fetch_index(match.group(1), arch, args.index_dir) for arch in args.arch or ARCHES}
        new_text, moves = rewrite(text, indexes)
    except (BumpError, OSError, tarfile.TarError) as error:
        print(f"apk_pin_bump: {error}", file=sys.stderr)
        return 1
    if moves:
        args.dockerfile.write_text(new_text)
    if args.summary:
        rows = "".join(f"| {name} | {old} | {new} |\n" for name, old, new in moves)
        args.summary.write_text(f"| package | was | now |\n|---|---|---|\n{rows}" if moves else "")
    for name, old, new in moves:
        print(f"{name}: {old} -> {new}")
    if not moves:
        print("no pin moved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
