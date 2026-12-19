#!/usr/bin/env bash
set -euo pipefail

# The bound knowledge launcher is the only final-note writer.
export TZ='Asia/Seoul'
: "${SEOYU_ROOT:?SEOYU_ROOT is required}"
K="$SEOYU_ROOT/var/knowledge/runtime"
PYTHON="$K/venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  printf 'daily setup: knowledge runtime interpreter is unavailable: %s\n' "$PYTHON" >&2
  exit 1
fi
"$PYTHON" - "$K" "$(dirname "$0")/ace_paths.py" <<'PY'
import datetime
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from pathlib import PurePosixPath
from zoneinfo import ZoneInfo

K = Path(sys.argv[1])
paths_spec = importlib.util.spec_from_file_location("daily_ace_paths", sys.argv[2])
paths_module = importlib.util.module_from_spec(paths_spec)
paths_spec.loader.exec_module(paths_module)
ACE_PATHS = paths_module.ACE_PATHS
sys.path.insert(0, str(Path(sys.argv[2]).parent))
sys.path.insert(0, str(Path(sys.argv[2]).parent / "scripts"))
import day_records
import render_daily
NOFOLLOW = os.O_NOFOLLOW


def fail(message):
    print(f"daily setup: {message}", file=sys.stderr)
    raise SystemExit(1)


def check_absolute_components(path, label, require_exists):
    if not path.is_absolute() or ".." in path.parts:
        fail(f"invalid {label} path: {path}")
    current = Path(path.anchor)
    missing = False
    for index, part in enumerate(path.parts[1:]):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            missing = True
            if require_exists:
                fail(f"{label} path does not exist: {current}")
            continue
        except OSError as error:
            fail(f"cannot inspect {label} path {current}: {error}")
        if missing:
            fail(f"invalid {label} path below a missing directory: {current}")
        if stat.S_ISLNK(info.st_mode):
            fail(f"symlink in {label} path: {current}")
        if index < len(path.parts[1:]) - 1 and not stat.S_ISDIR(info.st_mode):
            fail(f"non-directory in {label} path: {current}")
    if require_exists:
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            fail(f"cannot resolve {label} path {path}: {error}")
        if resolved != path:
            fail(f"{label} path is not canonical: {path}")
    return missing


def inspect_relative(root, relative, label):
    rel = PurePosixPath(relative)
    if rel.is_absolute() or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        fail(f"invalid {label} relative path: {relative}")
    path = root.joinpath(*rel.parts)
    missing = False
    for index, part in enumerate(rel.parts):
        current = root.joinpath(*rel.parts[:index + 1])
        try:
            info = current.lstat()
        except FileNotFoundError:
            missing = True
            continue
        except OSError as error:
            fail(f"cannot inspect {label} path {current}: {error}")
        if missing:
            fail(f"invalid {label} path below a missing directory: {current}")
        if stat.S_ISLNK(info.st_mode):
            fail(f"symlink in {label} path: {current}")
        if index < len(rel.parts) - 1 and not stat.S_ISDIR(info.st_mode):
            fail(f"non-directory in {label} path: {current}")
        try:
            if not current.resolve(strict=True).is_relative_to(root):
                fail(f"{label} path escapes its bound root: {current}")
        except OSError as error:
            fail(f"cannot resolve {label} path {current}: {error}")
    try:
        if not path.resolve(strict=False).is_relative_to(root):
            fail(f"{label} path escapes its bound root: {path}")
    except OSError as error:
        fail(f"cannot resolve {label} path {path}: {error}")
    if missing:
        return path, None
    return path, path.lstat()


def read_regular(path, label):
    try:
        descriptor = os.open(path, os.O_RDONLY | NOFOLLOW)
    except OSError as error:
        fail(f"cannot open {label} {path}: {error}")
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            fail(f"{label} is not a regular file: {path}")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def ensure_directory_tree(root, relative):
    rel = PurePosixPath(relative)
    if rel.is_absolute() or any(part in ("", ".", "..") for part in rel.parts):
        fail(f"invalid evidence directory: {relative}")
    current = root
    for part in rel.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except OSError as error:
                fail(f"cannot create vault evidence directory {current}: {error}")
            try:
                info = current.lstat()
            except OSError as error:
                fail(f"cannot inspect vault evidence directory {current}: {error}")
        except OSError as error:
            fail(f"cannot inspect vault evidence directory {current}: {error}")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            fail(f"unsafe vault evidence directory: {current}")
        if not current.resolve(strict=True).is_relative_to(root):
            fail(f"vault evidence path escapes the bound vault: {current}")
    return current


def write_new(path, data, label):
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
    except OSError as error:
        fail(f"cannot create {label} {path}: {error}")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        fail(f"cannot write {label} {path}: {error}")


def runtime_file(relative, executable=False):
    path, info = inspect_relative(K, relative, "knowledge runtime")
    if info is None or not stat.S_ISREG(info.st_mode):
        fail(f"knowledge runtime file is unavailable: {path}")
    if executable and not os.access(path, os.X_OK):
        fail(f"knowledge launcher is not executable: {path}")
    return path


def vault_git_head(vault):
    git = shutil.which("git")
    if not git:
        fail("git is unavailable for the required read-only vault baseline")
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        top = subprocess.run([git, "-C", str(vault), "rev-parse", "--show-toplevel"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=10,
                             env=environment, check=False)
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != vault:
            fail("bound vault is not the Git repository used for the daily baseline")
        head = subprocess.run([git, "-C", str(vault), "rev-parse", "--verify", "HEAD^{commit}"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=10,
                              env=environment, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        fail(f"read-only Git baseline lookup failed: {error}")
    value = head.stdout.strip()
    if head.returncode != 0 or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        fail("read-only Git baseline lookup failed; no null baseline is permitted")
    return value


if not K.is_absolute():
    fail("fixed knowledge runtime path is not absolute")
check_absolute_components(K, "knowledge runtime", True)
if not stat.S_ISDIR(K.lstat().st_mode):
    fail(f"knowledge runtime is not a directory: {K}")
install_path = runtime_file("install.json")
launcher = runtime_file("bin/knowledge", executable=True)
try:
    install = json.loads(read_regular(install_path, "knowledge install manifest").decode("utf-8"))
except (UnicodeDecodeError, json.JSONDecodeError) as error:
    fail(f"invalid knowledge install manifest {install_path}: {error}")
if not isinstance(install, dict):
    fail("knowledge install manifest must be an object")
vault_value = install.get("vault")
release = install.get("release")
if not isinstance(vault_value, str) or not vault_value:
    fail("knowledge install manifest has no bound vault path")
if not isinstance(release, str) or not release:
    fail("knowledge install manifest has no bound release")
vault = Path(vault_value)
check_absolute_components(vault, "bound vault", True)
try:
    vault = vault.resolve(strict=True)
except OSError as error:
    fail(f"cannot resolve bound vault {vault}: {error}")
if not stat.S_ISDIR(vault.lstat().st_mode):
    fail(f"bound vault is not a directory: {vault}")

today = datetime.datetime.now(ZoneInfo("Asia/Seoul"))
short = today.strftime("%y%m%d")
relative_note = f"{ACE_PATHS['daily']}/{today:%y-%m}/{short}.md"
relative_log = f"{ACE_PATHS['logs']}/{short}.md"
legacy_path = vault / f"{short}.md"
try:
    legacy_info = legacy_path.lstat()
except FileNotFoundError:
    legacy_info = None
except OSError as error:
    fail(f"cannot inspect legacy daily note {legacy_path}: {error}")
if legacy_info is not None:
    fail(f"migration-required: legacy root daily note exists: {legacy_path}")
note_path, note_info = inspect_relative(vault, relative_note, "canonical daily note")
log_path, log_info = inspect_relative(vault, relative_log, "canonical daily log")
if note_info is not None:
    if stat.S_ISLNK(note_info.st_mode):
        fail(f"canonical daily note is a symlink: {note_path}")
    if not stat.S_ISREG(note_info.st_mode):
        fail(f"canonical daily note collision is not a regular file: {note_path}")
    if note_info.st_size == 0:
        fail(f"canonical daily note is empty: {note_path}")
    if log_info is None:
        content = read_regular(note_path, "canonical daily note").decode("utf-8")
        _, core = render_daily._load_configured_runtime(K)
        if core.is_partial_current_note(content, short):
            print(f"daily setup: preserved partial pre-cutover note {note_path}")
            raise SystemExit(0)
        fail(f"canonical daily note has no matching regular detail log: {log_path}")
    if not stat.S_ISREG(log_info.st_mode):
        fail(f"canonical daily note has no matching regular detail log: {log_path}")
    if not read_regular(log_path, "canonical daily log").startswith(f"<!-- daily:log:{short} -->\n".encode()):
        fail(f"unowned canonical daily log: {log_path}")
    print(f"daily setup: unchanged canonical note {note_path}")
    raise SystemExit(0)
if log_info is not None:
    fail(f"canonical daily log exists without its note: {log_path}")

baseline = vault_git_head(vault)
run_id = f"daily-init-{short}-{uuid.uuid4().hex}"
evidence = ensure_directory_tree(vault, f".gjc/evidence/daily-init/{short}")
run_dir = evidence / run_id
try:
    os.mkdir(run_dir, 0o700)
except OSError as error:
    fail(f"cannot create owning-vault daily initialization evidence {run_dir}: {error}")
if stat.S_ISLNK(run_dir.lstat().st_mode) or not run_dir.resolve(strict=True).is_relative_to(vault):
    fail(f"unsafe daily initialization evidence path: {run_dir}")

content = (f"---\ntype: daily\ntitle: \"{short}\"\n"
           f"date: {today:%Y-%m-%d}\naliases: []\ntags: []\n"
           "daily_schema: 3\nstats: {github: null, slack: null, sessions: null}\n"
           "stat_coverage: {}\n---\n\n"
           f"# {short}\n\n## TODO\n\n" + "".join(
               f"<!-- daily:{name}:start -->\n## {name.title()}\n<!-- daily:{name}:end -->\n"
               for name in ("focus", "efforts", "atlas", "operations", "next")))
content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
log_content = f"<!-- daily:log:{short} -->\n# {short} detail\n"
log_hash = hashlib.sha256(log_content.encode("utf-8")).hexdigest()
manifest = {
    "schema": "knowledge/1",
    "release": release,
    "run_id": run_id,
    "root": str(vault),
    "baseline": baseline,
    "writer": "daily",
    "files": [{
        "path": relative_note,
        "operation": "create",
        "regions": ["daily:init"],
        "before_sha256": None,
        "after_sha256": content_hash,
        "protected_sha256": None,
        "content": content,
    }, {
        "path": relative_log,
        "operation": "create",
        "regions": ["daily:log"],
        "before_sha256": None,
        "after_sha256": log_hash,
        "protected_sha256": None,
        "content": log_content,
    }],
    "moves": [],
    "conflicts": [],
}
manifest_digest = hashlib.sha256(json.dumps(
    manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
).encode("utf-8")).hexdigest()
manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
manifest_path = run_dir / "manifest.json"
journal_path = run_dir / "journal.jsonl"
receipt_path = run_dir / "receipt.json"
write_new(manifest_path, manifest_bytes, "daily initialization manifest")

try:
    result = subprocess.run([str(launcher), "apply", "--writer", "daily",
                             "--manifest", str(manifest_path), "--journal", str(journal_path),
                             "--receipt", str(receipt_path)],
                            stdin=subprocess.DEVNULL, check=False)
except OSError as error:
    fail(f"cannot invoke guarded daily writer {launcher}: {error}; evidence: {run_dir}")
if result.returncode != 0:
    fail(f"guarded daily apply failed with exit {result.returncode}; evidence: {run_dir}")

try:
    receipt_bytes = read_regular(receipt_path, "daily apply receipt")
    receipt = json.loads(receipt_bytes.decode("utf-8"))
except (UnicodeDecodeError, json.JSONDecodeError) as error:
    fail(f"invalid or missing daily apply receipt {receipt_path}: {error}; evidence: {run_dir}")
if (not isinstance(receipt, dict) or receipt.get("schema") != "knowledge/1" or
        receipt.get("release") != release or
        receipt.get("run_id") != run_id or receipt.get("write_state") != "applied" or
        receipt.get("manifest_sha256") != manifest_digest or
        receipt.get("conflicts") != []):
    fail(f"daily apply receipt does not prove the expected guarded write: {receipt_path}")
files = receipt.get("files")
if not isinstance(files, list) or len(files) != 2:
    fail(f"daily apply receipt has an unexpected file set: {receipt_path}")
for relative, expected_hash in ((relative_note, content_hash), (relative_log, log_hash)):
    written = [entry for entry in files if isinstance(entry, dict) and entry.get("path") == relative]
    if len(written) != 1 or written[0].get("before_sha256") is not None or written[0].get("after_sha256") != expected_hash:
        fail(f"daily apply receipt has an unexpected artifact hash: {receipt_path}")
    artifact, info = inspect_relative(vault, relative, "canonical daily artifact after apply")
    if info is None or not stat.S_ISREG(info.st_mode) or hashlib.sha256(read_regular(artifact, "canonical daily artifact")).hexdigest() != expected_hash:
        fail(f"daily artifact differs from the guarded apply receipt: {artifact}")
note_path, note_info = inspect_relative(vault, relative_note, "canonical daily note after apply")
if note_info is None or not stat.S_ISREG(note_info.st_mode) or note_info.st_size == 0:
    fail(f"guarded apply did not create a regular canonical daily note: {note_path}")
if hashlib.sha256(read_regular(note_path, "canonical daily note")).hexdigest() != content_hash:
    fail(f"canonical daily note hash differs from the guarded apply receipt: {note_path}")
legacy_path = vault / f"{short}.md"
try:
    legacy_info = legacy_path.lstat()
except FileNotFoundError:
    legacy_info = None
except OSError as error:
    fail(f"cannot inspect legacy daily note after apply {legacy_path}: {error}")
if legacy_info is not None:
    fail(f"migration-required: legacy root daily note appeared during initialization: {legacy_path}")
print(f"daily setup: guarded canonical note created {note_path}; receipt {receipt_path}")
PY
