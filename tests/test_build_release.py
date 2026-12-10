"""Tests for the deterministic release archive builder."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[1]
GIT = [
    "git",
    "-c",
    "user.name=Release Test",
    "-c",
    "user.email=release-test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
]
COMMITTED = b'"""Committed."""\n'
UNCOMMITTED = b'"""Uncommitted worktree edit."""\n'


def _load_build_release() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "nuve_build_release_under_test", ROOT / "scripts" / "build_release.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> None:
    subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True)


def _make_repo(repo: Path, component: Path) -> Path:
    """Create a committed repo with a versioned component; return its module path."""

    package = repo / component
    (package / "translations").mkdir(parents=True)
    module = package / "__init__.py"
    module.write_bytes(COMMITTED)
    (package / "manifest.json").write_text(json.dumps({"version": "1.2.3"}))
    (package / "translations" / "en.json").write_text("{}\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1.2.3"\n')
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    return module


def _entries(archive: Path) -> dict[str, tuple[bytes, tuple[int, ...], int]]:
    with zipfile.ZipFile(archive) as bundle:
        return {
            info.filename: (bundle.read(info), info.date_time, info.external_attr >> 16)
            for info in bundle.infolist()
        }


@pytest.mark.parametrize("ignore_flag", ["--assume-unchanged", "--skip-worktree"])
def test_clean_build_packages_head_bytes_even_when_git_ignores_worktree_edits(
    tmp_path: Path, ignore_flag: str
) -> None:
    build_release = _load_build_release()
    component = build_release.COMPONENT
    module = _make_repo(tmp_path, component)
    relative = module.relative_to(tmp_path).as_posix()

    # Hide an uncommitted edit from git: the clean-worktree guard cannot see it.
    _git(tmp_path, "update-index", ignore_flag, relative)
    module.write_bytes(UNCOMMITTED)
    module.chmod(0o755)
    (tmp_path / component / "untracked.py").write_text("never shipped\n")
    assert build_release.component_is_clean(tmp_path) is True

    archive = build_release.build_archive(allow_dirty=False, root=tmp_path)
    assert archive == tmp_path / "dist" / "nuve-local-v1.2.3.zip"
    clean_bytes = archive.read_bytes()
    entries = _entries(archive)
    # Exactly the HEAD tree, in sorted order, with fixed metadata.
    with zipfile.ZipFile(archive) as bundle:
        assert (
            bundle.namelist()
            == sorted(entries)
            == [
                f"{component.as_posix()}/__init__.py",
                f"{component.as_posix()}/manifest.json",
                f"{component.as_posix()}/translations/en.json",
            ]
        )
    assert entries[relative][0] == COMMITTED
    assert {(stamp, mode) for _, stamp, mode in entries.values()} == {
        ((1980, 1, 1, 0, 0, 0), 0o100644)
    }
    checksum = archive.with_suffix(".zip.sha256").read_text()
    assert checksum == f"{hashlib.sha256(clean_bytes).hexdigest()}  {archive.name}\n"

    # Rebuilding is byte-identical.
    assert build_release.build_archive(allow_dirty=False, root=tmp_path).read_bytes() == (
        clean_bytes
    )

    # --allow-dirty deliberately packages tracked worktree bytes instead.
    dirty = _entries(build_release.build_archive(allow_dirty=True, root=tmp_path))
    assert dirty[relative] == (UNCOMMITTED, (1980, 1, 1, 0, 0, 0), 0o100644)
    assert set(dirty) == set(entries)


def test_clean_build_ignores_uncommitted_version_and_still_refuses_visible_edits(
    tmp_path: Path,
) -> None:
    build_release = _load_build_release()
    module = _make_repo(tmp_path, build_release.COMPONENT)

    # An uncommitted pyproject version bump outside the component cannot rename
    # a clean build, but it does make a dirty build's versions disagree.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.9.9"\n')
    archive = build_release.build_archive(allow_dirty=False, root=tmp_path)
    assert archive.name == "nuve-local-v1.2.3.zip"
    with pytest.raises(SystemExit, match="versions differ"):
        build_release.build_archive(allow_dirty=True, root=tmp_path)

    # A visible component edit is still refused in clean mode.
    module.write_bytes(UNCOMMITTED)
    with pytest.raises(SystemExit, match="--allow-dirty"):
        build_release.build_archive(allow_dirty=False, root=tmp_path)
