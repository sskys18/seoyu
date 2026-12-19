#!/usr/bin/env python3
"""Mac side of SilverBullet publication: export, pack, send, activate, reconcile.

Runs after Core has prepared `content/` (the same tree Quartz consumed). Exports it with
site/sb_export.py, packs one generation archive and drives ops/sb-publish.py on OCI over SSH:
`stage` (stdin archive), `activate`, `ack`. The local record (`sb-last-published.json`) advances
only after OCI reports the generation committed. A lost reply is reconciled with `ack` before
anything new is sent: `ok` records the generation, `pending` re-runs `activate`, `unknown` sends
a fresh generation. Transport is injected so the protocol is testable without SSH.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

# Repo layout: mac/ops/sb-send.py with site/ two levels up; installed layout: sb-send.py beside site/.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "site" if (HERE / "site").is_dir() else HERE.parents[1] / "site"))
import sb_export  # noqa: E402

GEN = re.compile(r"[0-9a-f]{32}\Z")
with open(os.environ["SEOYU_PROFILE"]) as _profile_file:
    _PROFILE = json.load(_profile_file)
REMOTE = ["ssh", "-i", _PROFILE["oci_ssh_key"],
          "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
          "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]
REMOTE.append(_PROFILE["oci_ssh_target"])
REMOTE_PUBLISH = ["/home/ubuntu/sb-site/app/sb-publish"]  # installed by ops/deploy.sh oci-sb


class CommandTransport:
    """Runs `prefix + sb-publish args`; the default prefix reaches OCI over SSH."""

    def __init__(self, prefix: list[str]):
        self.prefix = prefix

    def run(self, args: list[str], stdin: bytes | None = None) -> str:
        result = subprocess.run(self.prefix + args, input=stdin, stdout=subprocess.PIPE, check=True)
        return result.stdout.decode("utf-8").strip()


def pack(out: Path) -> bytes:
    """Archive exactly the export's members; no xattrs/AppleDouble, sorted, regular files only."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for top in ("space", "web", "manifest.json", "redirects.map.conf"):
            base = out / top
            paths = [base] if base.is_file() else sorted(p for p in base.rglob("*"))
            if base.is_dir():
                info = tarfile.TarInfo(top)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)
            for path in paths:
                if path.is_symlink():
                    raise ValueError(f"symlink in export: {path}")
                name = path.relative_to(out).as_posix()
                info = tarfile.TarInfo(name)
                if path.is_dir():
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
                else:
                    info.size = path.stat().st_size
                    info.mode = 0o644
                    with path.open("rb") as source:
                        archive.addfile(info, source)
    return buffer.getvalue()


def _record(path: Path) -> dict | None:
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("unsafe publication record")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("generation"), str) or not GEN.fullmatch(data["generation"]):
        raise ValueError("invalid publication record")
    return data


def _sync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, data: dict) -> None:
    """Durable replace: file contents and the directory entry are both on disk before returning."""
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    with tmp.open("rb") as stream:
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def _remove(path: Path) -> None:
    path.unlink()
    _sync_dir(path.parent)


def reconcile(state_dir: Path, transport) -> str | None:
    """Resolve an in-flight generation from a previous run. Returns the committed gen or None."""
    inflight = _record(state_dir / "sb-inflight.json")
    if inflight is None:
        return None
    gen = inflight["generation"]
    answer = transport.run(["ack", gen])
    if answer == "pending":
        transport.run(["activate"])
        answer = transport.run(["ack", gen])
    if answer == "ok":
        _write(state_dir / "sb-last-published.json", inflight)
        _remove(state_dir / "sb-inflight.json")
        return gen
    if answer == "unknown":
        _remove(state_dir / "sb-inflight.json")
        return None
    raise ValueError(f"unexpected ack answer: {answer!r}")


class Held(Exception):
    """OCI holds the release and this run does not carry its id; nothing was touched."""


def admit(transport, release_id: str | None) -> None:
    """Refuse before reconcile or stage: a held release only admits a run naming the same release id."""
    held = transport.run(["hold"])
    if held and held != release_id:
        raise Held(f"release {held} is held")
    if release_id and held != release_id:
        raise ValueError("release id given but no matching hold")


def publish(content: Path, state_dir: Path, transport, release_id: str | None = None) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    admit(transport, release_id)
    reconcile(state_dir, transport)
    return _publish_prepared(content, state_dir, transport, release_id, None)


def _publish_prepared(content: Path, state_dir: Path, transport, release_id: str | None, input_key: str | None) -> str:
    with tempfile.TemporaryDirectory(dir=state_dir, prefix="sb-export-") as scratch:
        out = Path(scratch) / "out"
        sb_export.export(content, out)
        problems = sb_export.check(out / "space", json.loads((out / "manifest.json").read_text(encoding="utf-8")))
        if problems:
            raise ValueError("export check failed: " + "; ".join(problems[:5]))
        archive = pack(out)
    stage_args = ["stage", "-"] + (["--release-id", release_id] if release_id else [])
    gen = transport.run(stage_args, stdin=archive)
    if not GEN.fullmatch(gen):
        raise ValueError(f"invalid generation from stage: {gen!r}")
    record = {"generation": gen}
    if input_key is not None:
        record["input_key"] = input_key
    _write(state_dir / "sb-inflight.json", record)  # durable before activation can commit remotely
    transport.run(["activate"])
    if transport.run(["ack", gen]) != "ok":
        raise ValueError("activation did not commit; in-flight record kept for reconciliation")
    _write(state_dir / "sb-last-published.json", record)
    _remove(state_dir / "sb-inflight.json")
    return gen


def _cleanup_intent(intent_path: Path) -> None:
    """Remove a restore intent whose target is already the durable Mac record. A failure here is only a warning:
    a surviving intent is finished by the next run without OCI calls, because its target equals the record."""
    try:
        _remove(intent_path)
    except OSError as exc:
        print(f"warning: restore committed but intent cleanup failed: {exc}", file=sys.stderr)


def restore_previous(state_dir: Path, transport, release_id: str | None = None) -> str:
    """Operator inverse bound to explicit generations: OCI moves from the recorded generation to its previous one,
    then the Mac record follows. The intent (source, target) is durable, so a retry after a lost reply resends the
    same pair and OCI treats it as already done instead of switching back."""
    admit(transport, release_id)
    if _record(state_dir / "sb-inflight.json") is not None:
        raise ValueError("in-flight generation must be reconciled before restoring")
    intent_path = state_dir / "sb-restore.json"
    current = _record(state_dir / "sb-last-published.json")
    if intent_path.exists():
        _sync_dir(state_dir)  # an intent from a run whose sync failed is not durable until this succeeds
        intent = json.loads(intent_path.read_text(encoding="utf-8"))
        source, target = intent["source"], intent["target"]
        if not GEN.fullmatch(source) or not GEN.fullmatch(target):
            raise ValueError("invalid restore intent")
        if current is not None and current["generation"] == target:
            _cleanup_intent(intent_path)  # restore already recorded; only cleanup was left, never call OCI again
            return target
    else:
        if current is None:
            raise ValueError("no published generation to restore from")
        source = current["generation"]
        target = json.loads(transport.run(["status"]))["previous"]
        if not isinstance(target, str) or not GEN.fullmatch(target):
            raise ValueError("OCI has no previous generation")
        _write(intent_path, {"source": source, "target": target})
    restore_args = ["restore-previous", source, target] + (["--release-id", release_id] if release_id else [])
    if transport.run(restore_args) != target or transport.run(["ack", target]) != "ok":
        raise ValueError("restore did not commit; intent kept for retry")
    _write(state_dir / "sb-last-published.json", {"generation": target})
    _cleanup_intent(intent_path)
    return target


def prepare(knowledge: Path, content: Path) -> None:
    """Core admission export and site prep into `content` (each under its own Core lease and staleness checks)."""
    if content.exists():
        shutil.rmtree(content)
    subprocess.run([str(knowledge), "site-export", "--out", str(content)], stdout=subprocess.DEVNULL, check=True)
    subprocess.run([str(knowledge), "site-prep", "--content", str(content)], stdout=subprocess.DEVNULL, check=True)


def _git(vault: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(vault), *args], text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"vault git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _verify_vault(vault: Path, commit: str | None = None) -> str:
    if Path(_git(vault, "rev-parse", "--show-toplevel")).resolve() != vault.resolve():
        raise ValueError(f"vault is not the root of its own worktree: {vault}")
    if (_git(vault, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            or _git(vault, "ls-files", "--others", "--directory", "--no-empty-directory")):
        raise ValueError(f"vault worktree is dirty: {vault}")
    head = _git(vault, "rev-parse", "--verify", "HEAD^{commit}")
    if commit is not None and head != commit:
        raise ValueError(f"vault HEAD changed: expected {commit}, got {head}")
    return head


def refresh_vault(vault: Path) -> str:
    _verify_vault(vault)
    _git(vault, "fetch", "--quiet", "origin")
    upstream = _git(vault, "rev-parse", "--symbolic-full-name", "@{upstream}")
    if not upstream.startswith("refs/remotes/origin/"):
        raise ValueError(f"vault upstream is not tracked from origin: {upstream}")
    commit = _git(vault, "rev-parse", "--verify", "@{upstream}^{commit}")
    _git(vault, "merge", "--ff-only", commit)
    return _verify_vault(vault, commit)


def input_key(commit: str, release_id: str | None, knowledge: Path) -> str:
    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    inputs = {
        "vault_commit": commit,
        "sb_export.py": digest(Path(sb_export.__file__)),
        "library_manifest": digest(sb_export.LIBRARY_MANIFEST),
        "brand_files": {name: digest(sb_export.BRAND_DIR / name) for name in sb_export.BRAND_FILES},
        "release_id": release_id,
        "core_install": digest(knowledge.parent.parent / "install.json"),
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def run_publish(knowledge: Path, content: Path, state_dir: Path, transport, release_id: str | None = None) -> tuple[str, str]:
    state_dir.mkdir(parents=True, exist_ok=True)
    admit(transport, release_id)
    reconcile(state_dir, transport)
    if knowledge.name != "knowledge" or knowledge.parent.name != "bin" or knowledge.parent.parent.name != ".knowledge":
        raise ValueError("--knowledge must be the runtime .knowledge/bin/knowledge launcher")
    vault = knowledge.parent.parent.parent / "vault"
    commit = refresh_vault(vault)
    key = input_key(commit, release_id, knowledge)
    last = _record(state_dir / "sb-last-published.json")
    if last is not None and last.get("input_key") == key:
        status = json.loads(transport.run(["status"]))
        if (not isinstance(status, dict) or not isinstance(status.get("phase"), str)
                or not isinstance(status.get("authorized"), list)
                or not all(isinstance(gen, str) for gen in status["authorized"])
                or not (status.get("committed") is None or isinstance(status["committed"], str))):
            raise ValueError("invalid publisher status")
        if (status["phase"] == "committed" and status.get("committed") == last["generation"]
                and last["generation"] in status["authorized"] and status.get("serving") is True
                and isinstance(status.get("builder"), str) and isinstance(status.get("builders"), dict)
                and status["builders"].get(last["generation"]) == status["builder"]):
            return "unchanged", last["generation"]
    prepare(knowledge, content)
    _verify_vault(vault, commit)
    return "published", _publish_prepared(content, state_dir, transport, release_id, key)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("content", type=Path, nargs="?", help="absolute content directory inside the site runtime project")
    parser.add_argument("--restore-previous", action="store_true", help="operator inverse instead of a publish")
    parser.add_argument("--knowledge", type=Path, help="installed Core launcher (var/site/runtime/.knowledge/bin/knowledge)")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--release-id")
    parser.add_argument("--transport-command", help="sb-publish command prefix (shell words); default SSH to OCI")
    args = parser.parse_args()
    prefix = shlex.split(args.transport_command) if args.transport_command else REMOTE + REMOTE_PUBLISH
    try:
        if args.restore_previous:
            print("restored", restore_previous(args.state_dir, CommandTransport(prefix), args.release_id))
            return 0
        if args.content is None or args.knowledge is None:
            parser.error("content and --knowledge are required to publish")
        status, generation = run_publish(args.knowledge, args.content, args.state_dir, CommandTransport(prefix), args.release_id)
        print(status, generation)
    except Held as exc:
        print(f"skipped: {exc}")  # scheduled runs exit quietly under a hold
        return 0
    except (OSError, ValueError, sb_export.ExportError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
