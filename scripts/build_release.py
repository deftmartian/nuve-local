"""Build a deterministic archive of the tracked Home Assistant component."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).parents[1]
COMPONENT = Path("custom_components/nuve_local")


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout


def _split_paths(output: bytes) -> list[Path]:
    return sorted(Path(item.decode()) for item in output.split(b"\0") if item)


def _tracked_component_files(root: Path = ROOT) -> list[Path]:
    """Return component files tracked in the index (the dirty-build file set)."""

    return _split_paths(_git(root, "ls-files", "-z", str(COMPONENT)))


def _head_component_files(root: Path = ROOT) -> list[Path]:
    """Return component files committed at HEAD (the clean-build file set)."""

    return _split_paths(
        _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", str(COMPONENT))
    )


def _head_bytes(root: Path, relative: Path) -> bytes:
    """Return the committed HEAD blob for one path, ignoring the worktree."""

    return _git(root, "show", f"HEAD:{relative.as_posix()}")


def component_is_clean(root: Path = ROOT) -> bool:
    """Return whether tracked component files match HEAD, in the worktree and index.

    This guard cannot see edits git is told to ignore (``skip-worktree`` or
    ``assume-unchanged``), which is why a clean build also reads every packaged
    file from HEAD rather than from the worktree.
    """

    for command in (
        ["git", "diff", "--quiet", "HEAD", "--", str(COMPONENT)],
        ["git", "diff", "--cached", "--quiet", "--", str(COMPONENT)],
    ):
        result = subprocess.run(command, cwd=root, check=False)
        if result.returncode == 1:
            return False
        if result.returncode != 0:
            raise SystemExit("git could not compare the component with HEAD")
    return True


def require_clean_component(*, allow_dirty: bool, root: Path = ROOT) -> None:
    """Refuse to build from uncommitted component changes unless explicitly allowed."""

    if allow_dirty or component_is_clean(root):
        return
    raise SystemExit(f"{COMPONENT} has uncommitted changes; commit them or pass --allow-dirty")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="build from worktree bytes even if tracked component files are uncommitted",
    )
    return parser.parse_args(argv)


def build_archive(*, allow_dirty: bool, root: Path = ROOT) -> Path:
    """Write ``dist/nuve-local-v<version>.zip`` and its checksum; return the archive.

    A clean build packages exactly the HEAD tree (paths and bytes come from git
    objects), so nothing uncommitted can ship even if git has been told to
    ignore a worktree edit. ``allow_dirty`` packages tracked worktree bytes.
    Entry order, timestamps and permissions are fixed, so the same input
    always yields byte-identical archives.
    """

    read: Callable[[Path], bytes]
    if allow_dirty:
        files = _tracked_component_files(root)

        def read(relative: Path) -> bytes:
            return (root / relative).read_bytes()

    else:
        require_clean_component(allow_dirty=False, root=root)
        files = _head_component_files(root)

        def read(relative: Path) -> bytes:
            return _head_bytes(root, relative)

    project = tomllib.loads(read(Path("pyproject.toml")).decode())
    manifest = json.loads(read(COMPONENT / "manifest.json"))
    version = project["project"]["version"]
    if manifest["version"] != version:
        raise SystemExit("pyproject.toml and manifest.json versions differ")
    if not files:
        raise SystemExit("no tracked component files found")

    output_dir = root / "dist"
    output_dir.mkdir(exist_ok=True)
    archive = output_dir / f"nuve-local-v{version}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for relative in files:
            info = zipfile.ZipInfo(relative.as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, read(relative))

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = archive.with_suffix(f"{archive.suffix}.sha256")
    checksum.write_text(f"{digest}  {archive.name}\n")
    return archive


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    archive = build_archive(allow_dirty=args.allow_dirty)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    print(f"built {archive.relative_to(ROOT)}")
    print(f"sha256 {digest}")


if __name__ == "__main__":
    main()
