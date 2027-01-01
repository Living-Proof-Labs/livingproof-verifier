# SPDX-License-Identifier: Apache-2.0
"""Scenario specs and world documents from the built-in catalog and extra paths.

The built-in catalog is the installed livingproof-scenario-parameters package (scenario
specs, scenarios/<id>/parameters.json) and the installed livingproof-worlds package
(worlds, worlds/<id>/<version>/world.json). It stays the default.

A run configuration may add extra paths under the top-level catalog object:

    "catalog": {
      "scenarios": ["catalog/scenarios", {"path": "/opt/customer/one/parameters.json"}],
      "worlds": ["../shared/worlds", {"path": "/opt/customer/w.json", "override": true}]
    }

Each entry is an absolute file or directory path, a path relative to the configuration
file's directory (or the explicit base_dir passed to load_catalog; a relative base_dir
passed directly resolves against the current working directory), or an object
{"path": ..., "override": true}. When no base directory is available (for example in a
packaged configuration), relative paths are refused. A scenario path is a parameters.json
file, a scenario directory holding one, or a directory of scenario directories
(<id>/parameters.json, also found one level deeper, so a scenarios/ root or a namespaced
<namespace>/<id>/ layout works). A world path is a world.json file, a <version> directory
holding one, or a directory of worlds (<id>/<version>/world.json).

Extra entries add to the built-in catalog. An extra scenario <id>@<revision> or world
<id>@<content_version> that repeats a built-in one, or one from another extra path, is
refused, unless that extra entry sets "override": true. An override replaces only a
built-in entry; two extra paths that define the same id are always refused. Nothing is read
from a repository or the network.
"""

from __future__ import annotations

import errno
import json
import os
import re
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

SCENARIO_ID = re.compile(r"[a-z0-9-]+")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SCENARIO_FILE = "parameters.json"
DESCRIPTION_FILE = "description.json"
WORLD_FILE = "world.json"
KINDS = ("scenarios", "worlds")


class CatalogError(ValueError):
    """The catalog configuration or one of its files cannot be used."""


@dataclass(frozen=True)
class ScenarioEntry:
    ref: str
    spec: bytes
    description: bytes | None
    source: str


@dataclass(frozen=True)
class WorldEntry:
    key: tuple[str, str]
    raw: bytes
    source: str


@dataclass
class Catalog:
    """Extra scenario and world entries, indexed by reference."""

    scenarios: dict[str, ScenarioEntry] = field(default_factory=dict)
    worlds: dict[tuple[str, str], WorldEntry] = field(default_factory=dict)


@dataclass(frozen=True)
class _PathEntry:
    path: Path
    override: bool


def _entries(catalog: Any, kind: str, base_dir: Path | None = None) -> list[_PathEntry]:
    if catalog is None:
        return []
    if not isinstance(catalog, dict):
        raise CatalogError(
            f"configuration 'catalog' must be an object, got {type(catalog).__name__}"
        )
    unknown = sorted(set(catalog) - set(KINDS))
    if unknown:
        raise CatalogError(
            f"configuration 'catalog' has unknown keys {unknown}; allowed keys: {list(KINDS)}"
        )
    raw = catalog.get(kind)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CatalogError(f"configuration 'catalog.{kind}' must be a list of paths")
    entries: list[_PathEntry] = []
    for index, item in enumerate(raw):
        label = f"catalog.{kind}[{index}]"
        override = False
        if isinstance(item, dict):
            extra = sorted(set(item) - {"path", "override"})
            if extra:
                raise CatalogError(f"configuration '{label}' has unknown keys {extra}")
            override = item.get("override", False)
            if not isinstance(override, bool):
                raise CatalogError(f"configuration '{label}.override' must be true or false")
            item = item.get("path")
        if not isinstance(item, str) or not item.strip():
            raise CatalogError(f"configuration '{label}' must be a non-empty path string")
        if "\x00" in item:
            raise CatalogError(
                f"configuration '{label}' has an invalid path {item!r}: embedded null byte"
            )
        try:
            path = Path(item)
            raw_link: Path | None = None
            if not path.is_absolute():
                if base_dir is None:
                    raise CatalogError(
                        f"configuration '{label}' must be an absolute path when no base directory "
                        f"is available (for example in a packaged config), got {item!r}"
                    )
                raw_link = base_dir / path
                try:
                    path = raw_link.resolve()
                except RuntimeError as exc:
                    raise CatalogError(
                        f"configuration '{label}' has an invalid path {item!r}: {exc}"
                    ) from exc
            exists = path.exists()
        except CatalogError:
            raise
        except (OSError, ValueError) as exc:
            raise CatalogError(
                f"configuration '{label}' has an invalid path {item!r}: {exc}"
            ) from exc
        if not exists:
            check_path = raw_link if raw_link is not None else path
            try:
                check_path.stat()
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise CatalogError(
                        f"configuration '{label}' has an invalid path {item!r}: "
                        f"Symlink loop at {check_path}"
                    ) from exc
            try:
                is_link = check_path.is_symlink()
            except OSError as exc:
                raise CatalogError(
                    f"configuration '{label}' has an invalid path {item!r}: {exc}"
                ) from exc
            if is_link:
                try:
                    target = os.readlink(check_path)
                except OSError:
                    target = None
                detail = (
                    f" (dangling symlink {check_path} -> {target})"
                    if target is not None
                    else f" (dangling symlink {check_path})"
                )
                raise CatalogError(f"configuration '{label}' path does not exist: {path}{detail}")
            raise CatalogError(f"configuration '{label}' path does not exist: {path}")
        entries.append(_PathEntry(path, override))
    return entries


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CatalogError(f"cannot read catalog file {path}: {exc}") from exc


def _json_object(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CatalogError(f"catalog file {path} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CatalogError(f"catalog file {path} must be a JSON object")
    return parsed


def _scenario_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if (path / SCENARIO_FILE).is_file():
        return [path / SCENARIO_FILE]
    found: list[Path] = []
    for child in sorted(p for p in path.iterdir() if p.is_dir()):
        if (child / SCENARIO_FILE).is_file():
            found.append(child / SCENARIO_FILE)
            continue
        for grandchild in sorted(p for p in child.iterdir() if p.is_dir()):
            if (grandchild / SCENARIO_FILE).is_file():
                found.append(grandchild / SCENARIO_FILE)
    if not found:
        raise CatalogError(
            f"no scenario specs found at {path}; expected a parameters.json file, a directory "
            "holding one, or a directory of <id>/parameters.json"
        )
    return found


def _world_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if (path / WORLD_FILE).is_file():
        return [path / WORLD_FILE]
    found = sorted(path.glob(f"*/*/{WORLD_FILE}")) + sorted(path.glob(f"*/{WORLD_FILE}"))
    found = [p for p in found if p.is_file()]
    if not found:
        raise CatalogError(
            f"no world documents found at {path}; expected a world.json file, a directory "
            "holding one, or a directory of <id>/<version>/world.json"
        )
    return found


def _scenario_entry(path: Path) -> ScenarioEntry:
    raw = _read(path)
    spec = _json_object(raw, path)
    scenario = spec.get("scenario")
    if not isinstance(scenario, dict):
        raise CatalogError(f"scenario spec {path} must have a 'scenario' object")
    name, revision = scenario.get("id"), scenario.get("revision")
    if not isinstance(name, str) or SCENARIO_ID.fullmatch(name) is None:
        raise CatalogError(f"scenario spec {path} has an invalid scenario.id {name!r}")
    if not isinstance(revision, str) or VERSION.fullmatch(revision) is None:
        raise CatalogError(f"scenario spec {path} has an invalid scenario.revision {revision!r}")
    description = path.parent / DESCRIPTION_FILE
    return ScenarioEntry(
        ref=f"{name}@{revision}",
        spec=raw,
        description=_read(description) if description.is_file() else None,
        source=str(path),
    )


def _world_entry(path: Path) -> WorldEntry:
    raw = _read(path)
    doc = _json_object(raw, path)
    world_id, version = doc.get("id"), doc.get("content_version")
    if not isinstance(world_id, str) or not world_id:
        raise CatalogError(f"world document {path} must have a non-empty string 'id'")
    if not isinstance(version, str) or not version:
        raise CatalogError(f"world document {path} must have a non-empty string 'content_version'")
    return WorldEntry(key=(world_id, version), raw=raw, source=str(path))


def builtin_scenario(ref: str) -> ScenarioEntry | None:
    """The built-in scenario for ref (<id>@<revision>), or None when not installed."""
    name, revision = ref.split("@", 1)
    if SCENARIO_ID.fullmatch(name) is None:
        return None
    try:
        directory = files("livingproof_scenario_parameters").joinpath("scenarios", name)
        spec_path = directory.joinpath(SCENARIO_FILE)
        if not spec_path.is_file():
            return None
        raw = spec_path.read_bytes()
    except (ModuleNotFoundError, OSError):
        return None
    try:
        have = json.loads(raw).get("scenario", {}).get("revision")
    except (ValueError, AttributeError):
        have = None
    if have != revision:
        return None
    desc = directory.joinpath(DESCRIPTION_FILE)
    return ScenarioEntry(
        ref=ref,
        spec=raw,
        description=desc.read_bytes() if desc.is_file() else None,
        source="livingproof-scenario-parameters",
    )


def builtin_scenario_revision(name: str) -> str | None:
    """The revision of built-in scenario name, or None when it is not installed."""
    if SCENARIO_ID.fullmatch(name) is None:
        return None
    try:
        spec_path = files("livingproof_scenario_parameters").joinpath(
            "scenarios", name, SCENARIO_FILE
        )
        if not spec_path.is_file():
            return None
        return json.loads(spec_path.read_bytes()).get("scenario", {}).get("revision")
    except (ModuleNotFoundError, OSError, ValueError, AttributeError):
        return None


def builtin_scenario_names() -> list[str]:
    try:
        root = files("livingproof_scenario_parameters").joinpath("scenarios")
        return sorted(
            entry.name for entry in root.iterdir() if entry.joinpath(SCENARIO_FILE).is_file()
        )
    except (ModuleNotFoundError, OSError):
        return []


def _builtin_worlds():
    try:
        import livingproof_worlds
    except ModuleNotFoundError as exc:
        if exc.name == "livingproof_worlds":
            return None
        raise
    return livingproof_worlds


def builtin_world_installed(world_id: str, version: str) -> bool:
    pkg = _builtin_worlds()
    if pkg is None:
        return False
    try:
        pkg.world_bytes(world_id, version)
    except LookupError:
        return False
    except Exception:  # noqa: BLE001 - an unreadable catalog entry is not a collision
        return False
    return True


def load_catalog(catalog: Any, base_dir: Path | None = None) -> Catalog:
    """Read the extra paths in catalog (the configuration's top-level catalog).

    Relative paths are resolved against base_dir (the configuration file's directory when
    run through run_verification; a relative base_dir passed directly resolves against the
    current working directory). When base_dir is None, relative paths are refused.
    """
    result = Catalog()
    for entry in _entries(catalog, "scenarios", base_dir=base_dir):
        for spec_path in _scenario_files(entry.path):
            item = _scenario_entry(spec_path)
            previous = result.scenarios.get(item.ref)
            if previous is not None:
                raise CatalogError(
                    f"scenario {item.ref} is defined by two extra catalog paths: "
                    f"{previous.source} and {item.source}; extra paths cannot override each other"
                )
            if not entry.override and builtin_scenario(item.ref) is not None:
                raise CatalogError(
                    f"scenario {item.ref} from {item.source} repeats a built-in scenario; "
                    'rename it or set "override": true on that catalog path to replace the '
                    "built-in scenario explicitly"
                )
            result.scenarios[item.ref] = item
    for entry in _entries(catalog, "worlds", base_dir=base_dir):
        for world_path in _world_files(entry.path):
            item = _world_entry(world_path)
            previous = result.worlds.get(item.key)
            label = f"{item.key[0]}@{item.key[1]}"
            if previous is not None:
                raise CatalogError(
                    f"world {label} is defined by two extra catalog paths: "
                    f"{previous.source} and {item.source}; extra paths cannot override each other"
                )
            if not entry.override and builtin_world_installed(*item.key):
                raise CatalogError(
                    f"world {label} from {item.source} repeats a built-in world, whose "
                    "simulator realization would take precedence; give the private world its "
                    'own id or content_version, or set "override": true on that catalog path'
                )
            result.worlds[item.key] = item
    return result


def find_scenario(catalog: Catalog, ref: str) -> ScenarioEntry | None:
    """The scenario entry for ref: an extra one, else the built-in one."""
    extra = catalog.scenarios.get(ref)
    if extra is not None:
        return extra
    return builtin_scenario(ref)


def find_world(catalog: Catalog, world_id: str, version: str) -> WorldEntry | None:
    """The extra world for world_id and version, or None."""
    return catalog.worlds.get((world_id, version))
