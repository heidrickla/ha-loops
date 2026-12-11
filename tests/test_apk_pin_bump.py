"""The apk pin rewrite against a hand-made APKINDEX: a moved version, nothing moved, a missing package."""

import importlib.util
import io
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "apk_pin_bump.py"
spec = importlib.util.spec_from_file_location("apk_pin_bump", SCRIPT)
bump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump)

INDEX = """C:Q1aaa=
P:python3
V:3.14.11-r0
A:x86_64

C:Q1bbb=
P:ca-certificates
V:20261020-r0
A:x86_64

C:Q1ccc=
P:tzdata
V:2026f-r0
A:x86_64

"""

DOCKERFILE = """FROM ghcr.io/home-assistant/base:3.24@sha256:5021aac8a4b7f2a1397e23a9749dfe9f736463ffa471df6b200216c68d530fe6
SHELL ["/bin/ash", "-o", "pipefail", "-c"]
RUN apk add --no-cache python3=3.14.10-r2 ca-certificates=20261020-r0 tzdata=2026f-r0 \\
 && python3 -c "print('a=b')"
"""


def tar_of(index: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        data = index.encode()
        info = tarfile.TarInfo("APKINDEX")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def index_dir(tmp_path: Path, main: str, community: str = "", arches=("x86_64", "aarch64")) -> Path:
    for arch in arches:
        for repo, text in (("main", main), ("community", community)):
            target = tmp_path / arch / repo
            target.mkdir(parents=True)
            (target / "APKINDEX.tar.gz").write_bytes(tar_of(text))
    return tmp_path


def run(tmp_path: Path, main: str, community: str = "", arches=("x86_64", "aarch64")) -> tuple[int, str, str]:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(DOCKERFILE)
    summary = tmp_path / "summary.md"
    sys.argv = ["apk_pin_bump.py", str(dockerfile), "--summary", str(summary), "--index-dir", str(index_dir(tmp_path / "idx", main, community, arches))]
    for arch in arches:
        sys.argv += ["--arch", arch]
    code = bump.main()
    return code, dockerfile.read_text(), summary.read_text() if summary.exists() else ""


def test_moved_version_is_rewritten(tmp_path):
    code, text, summary = run(tmp_path, INDEX)
    assert code == 0
    assert "python3=3.14.11-r0 ca-certificates=20261020-r0 tzdata=2026f-r0" in text
    assert "python3=3.14.10-r2" not in text
    assert "print('a=b')" in text
    assert "| python3 | 3.14.10-r2 | 3.14.11-r0 |" in summary


def test_nothing_moved_leaves_the_file_and_summary_empty(tmp_path):
    code, text, summary = run(tmp_path, INDEX.replace("3.14.11-r0", "3.14.10-r2"))
    assert code == 0
    assert text == DOCKERFILE
    assert summary == ""


def test_package_in_community_is_found(tmp_path):
    main = INDEX.split("C:Q1ccc=")[0]
    community = "C:Q1ccc=\nP:tzdata\nV:2026g-r0\n\n"
    code, text, _ = run(tmp_path, main, community)
    assert code == 0
    assert "tzdata=2026g-r0" in text


def test_missing_package_fails_and_keeps_the_pin(tmp_path, capsys):
    code, text, summary = run(tmp_path, INDEX.split("C:Q1ccc=")[0])
    assert code == 1
    assert "tzdata is not in the x86_64 index" in capsys.readouterr().err
    assert text == DOCKERFILE
    assert summary == ""


def test_architectures_that_disagree_fail(tmp_path, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(DOCKERFILE)
    indexes = {"x86_64": bump.parse_index(INDEX), "aarch64": bump.parse_index(INDEX.replace("3.14.11-r0", "3.14.10-r2"))}
    with pytest.raises(bump.BumpError, match="differs between architectures"):
        bump.rewrite(DOCKERFILE, indexes)


def test_architecture_override_accepts_another_alpine_architecture(tmp_path):
    code, text, _ = run(tmp_path, INDEX, arches=("riscv64",))
    assert code == 0
    assert "python3=3.14.11-r0" in text


def test_architecture_override_checks_the_name_before_reading_indexes(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(DOCKERFILE)
    monkeypatch.setattr(sys, "argv", ["apk_pin_bump.py", str(dockerfile), "--arch", "riscv 64"])

    def unexpected_fetch(*args):
        pytest.fail("invalid architecture reached index lookup")

    monkeypatch.setattr(bump, "fetch_index", unexpected_fetch)
    with pytest.raises(SystemExit) as error:
        bump.main()
    assert error.value.code == 2
    assert "expected an Alpine architecture name" in capsys.readouterr().err
    assert dockerfile.read_text() == DOCKERFILE


def test_dockerfile_without_pins_fails():
    with pytest.raises(bump.BumpError, match="no name=version pin"):
        bump.rewrite("FROM ghcr.io/home-assistant/base:3.24\nRUN apk add --no-cache python3\n", {"x86_64": bump.parse_index(INDEX)})


def test_the_repo_dockerfile_pins_are_found():
    dockerfiles = [p for p in SCRIPT.parent.parent.glob("*/Dockerfile")]
    assert dockerfiles
    text = dockerfiles[0].read_text()
    assert bump.FROM_RE.search(text)
    assert bump.APK_ADD_RE.search(text)
    assert bump.PIN_RE.search(bump.APK_ADD_RE.search(text).group(2))
