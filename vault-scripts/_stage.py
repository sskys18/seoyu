from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any


VAULT = Path(__file__).resolve().parents[2]
STAGE_SCHEMA = "daily.project-stage.v1"
_SHA_RE = re.compile(r"[0-9a-f]{40,64}\Z")


def _absolute_path(value: str | Path, label: str) -> Path:
    if not isinstance(value, (str, Path)) or not value:
        raise ValueError(f"{label} must be an absolute path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be an absolute path without '..'")
    return path


def _reject_symlink_components(path: Path) -> None:
    cursor = Path(path.anchor)
    for component in path.parts[1:]:
        cursor /= component
        if cursor.is_symlink():
            raise ValueError(f"Symlink path refused: {cursor}")


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _load_core(runtime: Path):
    install_path = runtime / "install.json"
    release_path = runtime / "state" / "release.json"
    _reject_symlink_components(install_path)
    _reject_symlink_components(release_path)
    install = json.loads(install_path.read_text(encoding="utf-8"))
    release = json.loads(release_path.read_text(encoding="utf-8"))
    if not isinstance(install, dict) or not isinstance(release, dict):
        raise ValueError("Installed knowledge runtime documents are invalid")
    try:
        manifest_sha256 = hashlib.sha256(json.dumps(
            install, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        raise ValueError("Installed knowledge manifest is invalid") from None
    if release.get("manifest_sha256") != manifest_sha256:
        raise ValueError("Install document does not match the release manifest")

    source_root_value = install.get("source_root")
    files = install.get("files")
    if (not isinstance(source_root_value, str) or not Path(source_root_value).is_absolute() or
            not isinstance(files, dict)):
        raise ValueError("Installed knowledge bindings are invalid")
    source_root = Path(source_root_value)
    core_relative = "vault-pipeline/vault.py"
    expected = files.get(core_relative)
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Installed knowledge Core hash is missing or invalid")
    core_path = source_root / core_relative
    _reject_symlink_components(core_path)
    if not source_root.is_dir() or not core_path.is_file():
        raise ValueError("Installed knowledge Core is unavailable")
    if hashlib.sha256(core_path.read_bytes()).hexdigest() != expected:
        raise ValueError("Installed knowledge Core does not match the install manifest")

    spec = importlib.util.spec_from_file_location("daily_index_knowledge_vault", core_path)
    if spec is None or spec.loader is None:
        raise ValueError("Canonical knowledge Core is unavailable")
    core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = core
    spec.loader.exec_module(core)
    return core


class Stage:
    def __init__(self, vault: Path, directory: Path, core: Any):
        self.vault = vault
        self._directory = directory
        self._files = directory / "files"
        self._core = core

    @classmethod
    def from_args(cls, args) -> "Stage":
        vault = VAULT
        stage_dir = _absolute_path(args.stage, "--stage")
        _reject_symlink_components(vault)
        _reject_symlink_components(stage_dir)

        evidence_root = vault / ".gjc" / "evidence"
        if stage_dir == evidence_root or not _is_within(stage_dir, evidence_root):
            raise ValueError(f"Stage directory must be under {evidence_root}")
        if not stage_dir.is_dir():
            raise ValueError(f"Stage directory is unavailable: {stage_dir}")

        stage_json = stage_dir / "stage.json"
        _reject_symlink_components(stage_json)
        if not stage_json.is_file():
            raise ValueError(f"Stage manifest is unavailable: {stage_json}")
        manifest = json.loads(stage_json.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema") != STAGE_SCHEMA:
            raise ValueError("Invalid project stage schema")

        stage_vault = _absolute_path(manifest.get("vault"), "stage vault")
        if stage_vault != vault:
            raise ValueError("Project stage vault does not match this helper's vault")
        runtime = _absolute_path(manifest.get("runtime"), "stage runtime")
        baseline = manifest.get("baseline")
        if not isinstance(baseline, str) or not _SHA_RE.fullmatch(baseline):
            raise ValueError("Project stage baseline must be a Git commit SHA")
        revision = manifest.get("revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise ValueError("Project stage requires a frozen Daily revision")
        if getattr(args, "provisional", None) != revision:
            raise ValueError("Project stage and provisional Daily revision differ")

        return cls(vault, stage_dir, _load_core(runtime))

    def _relative_target(self, target: Path) -> Path:
        path = Path(target)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Stage target must be an absolute vault path without '..'")
        try:
            relative = path.relative_to(self.vault)
        except ValueError:
            raise ValueError(f"Stage target is outside the vault: {path}") from None
        if not relative.parts:
            raise ValueError("Stage target must name a path inside the vault")
        _reject_symlink_components(path)
        return relative

    def _staged_path(self, relative: Path) -> Path:
        path = self._files / relative
        _reject_symlink_components(path)
        return path

    def exists(self, target: Path) -> bool:
        relative = self._relative_target(target)
        staged = self._staged_path(relative)
        return staged.exists() or (self.vault / relative).exists()

    def read_text(self, target: Path) -> str:
        relative = self._relative_target(target)
        staged = self._staged_path(relative)
        if staged.exists():
            if not staged.is_file():
                raise ValueError(f"Staged target is not a file: {staged}")
            return staged.read_text(encoding="utf-8")
        original = self.vault / relative
        if not original.is_file():
            raise FileNotFoundError(original)
        return original.read_text(encoding="utf-8")

    def write_text(self, target: Path, text: str) -> None:
        relative = self._relative_target(target)
        staged = self._staged_path(relative)
        if staged.exists() and not staged.is_file():
            raise ValueError(f"Staged target is not a file: {staged}")

        if self._files.is_symlink():
            raise ValueError(f"Symlink path refused: {self._files}")
        if not self._files.exists():
            self._files.mkdir()
        if not self._files.is_dir():
            raise ValueError(f"Staging path component is not a directory: {self._files}")

        parent = self._files
        for component in relative.parts[:-1]:
            parent /= component
            if parent.is_symlink():
                raise ValueError(f"Symlink path refused: {parent}")
            if not parent.exists():
                parent.mkdir()
            if not parent.is_dir():
                raise ValueError(f"Staging path component is not a directory: {parent}")

        staged = parent / relative.name
        _reject_symlink_components(staged)
        if staged.exists() and not staged.is_file():
            raise ValueError(f"Staged target is not a file: {staged}")
        staged.write_text(text, encoding="utf-8")

    def list_dir(self, directory: Path) -> list[Path]:
        relative = self._relative_target(directory)
        children: set[str] = set()
        for source in (self.vault / relative, self._staged_path(relative)):
            if not source.exists():
                continue
            if not source.is_dir():
                raise ValueError(f"Stage directory target is not a directory: {source}")
            for child in source.iterdir():
                _reject_symlink_components(child)
                children.add(child.name)
        return [self.vault / relative / name for name in sorted(children)]

    def patch_frontmatter(self, text: str, updates: dict) -> str:
        return self._core.patch_frontmatter(text, updates)


def add_stage_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stage", required=True, metavar="DIR")
    parser.add_argument("--provisional", help="Frozen input revision to include before its guarded apply")
