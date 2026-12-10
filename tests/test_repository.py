"""Repository-maintenance invariants."""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[1]


def test_release_versions_are_consistent() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    manifest = json.loads((ROOT / "custom_components/nuve_local/manifest.json").read_text())
    changelog = (ROOT / "CHANGELOG.md").read_text()

    version = project["project"]["version"]
    assert manifest["version"] == version
    assert f"## {version} -" in changelog


def _home_assistant_pin() -> str:
    dev = tomllib.loads((ROOT / "pyproject.toml").read_text())["dependency-groups"]["dev"]
    return next(spec.split("==", 1)[1] for spec in dev if spec.startswith("homeassistant=="))


def _load_build_release() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "nuve_build_release", ROOT / "scripts" / "build_release.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_build_refuses_uncommitted_component_changes(tmp_path: Path) -> None:
    build_release = _load_build_release()
    git = [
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

    def run(*args: str) -> None:
        subprocess.run([*git, *args], cwd=tmp_path, check=True, capture_output=True)

    component = tmp_path / build_release.COMPONENT
    component.mkdir(parents=True)
    module = component / "__init__.py"
    module.write_text('"""Committed."""\n')
    (tmp_path / "README.md").write_text("outside the component\n")
    run("init", "-q")
    run("add", ".")
    run("commit", "-q", "-m", "initial")

    assert build_release.component_is_clean(tmp_path) is True
    build_release.require_clean_component(allow_dirty=False, root=tmp_path)

    # Changes outside the component never block a build.
    (tmp_path / "README.md").write_text("edited\n")
    assert build_release.component_is_clean(tmp_path) is True

    # An unstaged edit to a tracked component file blocks it...
    module.write_text('"""Edited."""\n')
    assert build_release.component_is_clean(tmp_path) is False
    with pytest.raises(SystemExit, match="--allow-dirty"):
        build_release.require_clean_component(allow_dirty=False, root=tmp_path)
    # ...unless explicitly allowed.
    build_release.require_clean_component(allow_dirty=True, root=tmp_path)

    # A staged edit blocks it as well.
    run("add", str(module.relative_to(tmp_path)))
    assert build_release.component_is_clean(tmp_path) is False
    run("commit", "-q", "-m", "edit")
    assert build_release.component_is_clean(tmp_path) is True

    assert build_release.parse_args([]).allow_dirty is False
    assert build_release.parse_args(["--allow-dirty"]).allow_dirty is True

    # A repository git cannot compare (no HEAD yet) fails closed instead of building.
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    subprocess.run([*git, "init", "-q"], cwd=unborn, check=True, capture_output=True)
    with pytest.raises(SystemExit, match="could not compare"):
        build_release.component_is_clean(unborn)


def test_home_assistant_minimum_is_consistent() -> None:
    """hacs.json is the single source of the supported minimum; prose must follow it."""
    minimum = json.loads((ROOT / "hacs.json").read_text())["homeassistant"]
    readme = (ROOT / "README.md").read_text()
    deployment = (ROOT / "docs/deployment.md").read_text()

    claimed = {
        *re.findall(r"Home Assistant (\d{4}\.\d+\.\d+) or newer", readme),
        *re.findall(r"Home Assistant (\d{4}\.\d+\.\d+) or newer", deployment),
        *re.findall(r"Home%20Assistant-(\d{4}\.\d+\.\d+)%2B", readme),
    }
    assert claimed == {minimum}

    pin = tuple(int(part) for part in _home_assistant_pin().split("."))
    assert pin >= tuple(int(part) for part in minimum.split("."))


def test_docs_do_not_quote_a_stale_home_assistant_pin() -> None:
    """Renovate bumps the pin without touching prose, so prose must not drift from it."""
    pin = _home_assistant_pin()
    pages = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    stale = [
        f"{page.relative_to(ROOT)}: {quoted}"
        for page in pages
        for quoted in re.findall(r"pinned to `?(\d{4}\.\d+\.\d+)", page.read_text())
        if quoted != pin
    ]
    assert not stale


def test_english_translation_matches_source_strings() -> None:
    strings = json.loads((ROOT / "custom_components/nuve_local/strings.json").read_text())
    translation = json.loads(
        (ROOT / "custom_components/nuve_local/translations/en.json").read_text()
    )

    assert translation == strings


_HA_ERRORS = frozenset({"ServiceValidationError", "HomeAssistantError"})


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _raised_translation_keys() -> dict[str, set[str]]:
    """Return every exception translation key the integration can raise, by file.

    Literal ``translation_key="..."`` arguments of HA error constructors are
    collected directly. Keys routed through a helper are collected too: the
    first argument of ``_validation_error(...)``, ``invalid_translation_key``
    on entity descriptions, the climate validators' ``error_key`` argument,
    and the string constants of the ``_CONTROL_ERRORS``
    table and its ``control_failed`` fallback.
    """

    keys: dict[str, set[str]] = {}
    for path in sorted((ROOT / "custom_components/nuve_local").rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node)
                for keyword in node.keywords:
                    if not isinstance(keyword.value, ast.Constant):
                        continue
                    if (
                        (keyword.arg == "translation_key" and name in _HA_ERRORS)
                        # Entity descriptions carry the key their error raises.
                        or keyword.arg == "invalid_translation_key"
                        # Climate validators forward the key to _validation_error.
                        or keyword.arg == "error_key"
                    ):
                        found.add(keyword.value.value)
                if name == "_validation_error" and node.args:
                    argument = node.args[0]
                    if isinstance(argument, ast.Constant):
                        found.add(argument.value)
            elif (
                isinstance(node, ast.AnnAssign | ast.Assign)
                and "_CONTROL_ERRORS" in ast.unparse(node)
                and node.value is not None
            ):
                found.update(
                    item.value
                    for item in ast.walk(node.value)
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                )
            elif isinstance(node, ast.Tuple) and any(
                isinstance(item, ast.Name) and item.id == "HomeAssistantError" for item in node.elts
            ):
                found.update(
                    item.value
                    for item in node.elts
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                )
        if found:
            keys[str(path.relative_to(ROOT))] = found
    return keys


def test_every_raised_translation_key_has_an_exception_message() -> None:
    raised = _raised_translation_keys()
    every_key = set().union(*raised.values())
    # The scan must see the literal and the helper-routed keys, or it proves nothing.
    assert {"invalid_display_option", "night_mode_times_equal"} <= every_key
    assert {"invalid_temperature", "temperature_required"} <= raised[
        "custom_components/nuve_local/climate.py"
    ]
    assert {"control_not_ready", "control_failed"} <= raised[
        "custom_components/nuve_local/entity.py"
    ]
    assert "invalid_display_brightness" in raised["custom_components/nuve_local/number.py"]
    for relative in ("strings.json", "translations/en.json"):
        exceptions = json.loads((ROOT / "custom_components/nuve_local" / relative).read_text())[
            "exceptions"
        ]
        missing = {
            f"{path}: {key}"
            for path, keys in raised.items()
            for key in keys
            if "message" not in exceptions.get(key, {})
        }
        assert not missing, relative


def test_public_markdown_links_resolve() -> None:
    """Research notes live in a private repository; public docs must not link to them."""
    pages = [ROOT / "README.md", ROOT / "CHANGELOG.md", *sorted((ROOT / "docs").glob("*.md"))]
    missing = []
    for page in pages:
        for target in re.findall(r"\]\(([^)\s]+)\)", page.read_text()):
            path = target.split("#", 1)[0]
            if not path or re.match(r"[a-z]+:", path):
                continue
            if not (page.parent / path).exists():
                missing.append(f"{page.relative_to(ROOT)} -> {target}")
    assert not missing
