#!/bin/bash
# Deploy a host mirror to that host. The only sanctioned way to change code on OCI.
#   ops/deploy.sh oci|oci-gajaeway deploy every file under the selected mirror that differs from the host
#   ops/deploy.sh oci tg/collector.js       deploy only the given paths (relative to the selected mirror)
#   ops/deploy.sh oci --force ...           also overwrite files changed on the host since the last deploy
# oci/ mirrors the OCI host /workspace (always on: the Telegram collector, alertd, tg.db and the sender).
# Steps: drift check against ops/deployed-<host>.sha256 -> back up old files to /workspace/_deploy-bak/<ts>/ -> upload
# -> verify hashes -> syntax check -> npm ci / restart collector, alertd if their code changed -> sync crontab from
# ops/<host>-crontab -> update the lock. Before uploading, the docs gate requires the docs/system page covering each
# changed file to have been edited since that page's last deploy ($SEOYU_PRIVATE/locks/documented.sha256).
# Trending release (oci, any file of T_FILES changed): only as a full `ops/deploy.sh oci`. Files are staged and checked
# first, alert/dispatch.sh holds the release (no daemon/sender admission), the guards go live, pre-hold senders are
# drained, then the rest is moved in and tg.db migrated. The release stays held until `ops/deploy.sh oci --reopen`
# a failure at any step stays held.
# Requires SEOYU_ROOT (this checkout), SEOYU_PROFILE (private settings JSON) and SEOYU_PRIVATE (private state directory
# holding locks/deployed-*.sha256, locks/documented.sha256, crontab/<host> and docs/system/*.md).
set -euo pipefail
: "${SEOYU_ROOT:?SEOYU_ROOT must name this checkout}"
: "${SEOYU_PRIVATE:?SEOYU_PRIVATE must name the private state directory}"
: "${SEOYU_PROFILE:?SEOYU_PROFILE must name the private settings file}"
export SEOYU_ROOT SEOYU_PRIVATE SEOYU_PROFILE

# render_launchagent <template> <out>: fill @SEOYU_ROOT@ and @HOME@ and give the job the three private locations it reads.
# Placeholders that sb-install fills later (@SB_*@) are left in place; any other unknown token aborts.
render_launchagent() {
  /usr/bin/python3 - "$1" "$2" <<'PY'
import os, plistlib, re, sys
source, destination = sys.argv[1:]
root = os.environ["SEOYU_ROOT"]
with open(source, "rb") as stream:
    plist = plistlib.load(stream)
def fill(value):
    if isinstance(value, str):
        value = value.replace("@SEOYU_ROOT@", root).replace("@HOME@", os.environ["HOME"])
        unknown = set(re.findall(r"@[A-Z0-9_]+@", value)) - {"@SB_INSTALLED@", "@SB_MANIFEST_SHA256@"}
        if unknown:
            raise SystemExit(f"{source}: unknown placeholder {sorted(unknown)}")
        return value
    if isinstance(value, list):
        return [fill(item) for item in value]
    if isinstance(value, dict):
        return {key: fill(item) for key, item in value.items()}
    return value
plist = fill(plist)
environment = plist.setdefault("EnvironmentVariables", {})
for name in ("SEOYU_ROOT", "SEOYU_PROFILE", "SEOYU_PRIVATE"):
    environment[name] = os.environ[name]
with open(destination, "wb") as stream:
    plistlib.dump(plist, stream)
PY
}

install_knowledge_runtime() {
  python3 - "$@" <<'PY'
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys

project_arg, source_arg, runtime_arg, vault_arg = sys.argv[1:5]
options = sys.argv[5:]
staged_only = "--staged-only" in options
anchor_arg = evidence_arg = None
hold_release = spread_chat = None
if "--spread-chat" in options:
    at = options.index("--spread-chat")
    spread_chat = options[at + 1] if at + 1 < len(options) else None
if "--hold-release" in options:
    at = options.index("--hold-release")
    hold_release = options[at + 1] if at + 1 < len(options) else None
if "--crosswalk-anchor" in options:
    at = options.index("--crosswalk-anchor")
    anchor_arg = options[at + 1] if at + 1 < len(options) else None
    evidence_arg = options[at + 2] if at + 2 < len(options) else None
expected = (["--staged-only"] if staged_only else []) + (["--crosswalk-anchor", anchor_arg, evidence_arg] if anchor_arg else []) + (["--hold-release", hold_release] if hold_release else []) + (["--spread-chat", spread_chat] if spread_chat else [])
if (len(sys.argv) < 5 or sorted(options) != sorted(expected)
        or ("--crosswalk-anchor" in options and not (anchor_arg and evidence_arg))):
    raise SystemExit("invalid knowledge runtime installer arguments")
# A migration maintenance release may seal one crosswalk anchor (evidence/vault-ace/stage/crosswalk-anchor-schema.md)
# into install.json, so it is covered by the install hash that every lease check compares.
ANCHOR_PINS = {"old_commit", "old_overlay_sha256", "new_tree", "final_tree", "new_overlay_sha256", "overlay_exclusions",
               "index_sha256", "scripts_manifest_sha256", "path_manifest_sha256", "old_core_sha256",
               "old_index_sha256", "link_rewriter_sha256", "path_mapper_sha256", "old_bundle_sha256", "v1_bundle_sha256"}
required = (
    "knowledge.py", "vault-pipeline/vault.py", "vault-pipeline/compile.py", "vault-pipeline/crosswalk.py",
    "research-index/index.py", "research-index/primary_sources.py", "research-index/search.py",
)
site_policy_files = ("site/vault_export.py", "site/prep_content.py")
schema = "knowledge/1"
runtime = Path(os.path.abspath(runtime_arg))
state_dir = runtime / "state"
state_path = state_dir / "release.json"
install_path = runtime / "install.json"
launcher_path = runtime / "bin/knowledge"
requirements_state = state_dir / "requirements.sha256"
venv_path = runtime / "venv"
python_path = venv_path / "bin/python"
stage_venv = runtime / f".venv-stage-{os.getpid()}"
backup_venv = runtime / f".venv-backup-{os.getpid()}"
stage_install = runtime / f".install-check-{os.getpid()}"
evidence_target = runtime / "crosswalk-evidence"
stage_evidence = runtime / f".crosswalk-stage-{os.getpid()}"
backup_evidence = runtime / f".crosswalk-backup-{os.getpid()}"
lock_file = None
created_venv = replaced_venv = activation_started = False
evidence_replaced = evidence_backed_up = False
prior = None
old_install = old_launcher = old_requirements_state = None

hold_path = runtime / "release-hold.json"

def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def atomic_write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError(f"refusing symlink: {path}")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def snapshot(path):
    if path.is_symlink():
        raise RuntimeError(f"refusing symlink: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise RuntimeError(f"expected a regular file: {path}")
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def restore(path, previous):
    if previous is None:
        if path.exists() or path.is_symlink():
            path.unlink()
    else:
        data, mode = previous
        atomic_write(path, data, mode)


def run(argv, label):
    result = subprocess.run(argv, text=True, capture_output=True)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise RuntimeError(f"{label} failed: {detail or result.returncode}")
    return result.stdout.strip()


def python_details(executable):
    output = run(
        [executable, "-c", "import json,sys,sysconfig; print(json.dumps({'version':list(sys.version_info[:3]),'base':sys.base_prefix,'soabi':sysconfig.get_config_var('SOABI')}))"],
        "python interpreter probe",
    )
    details = json.loads(output)
    if tuple(details.get("version", ())) < (3, 10):
        raise RuntimeError("python3 is below the knowledge runtime minimum of 3.10")
    return details


def pins_from(path):
    pins = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.+-]*)", value)
        if match is None:
            raise RuntimeError("requirements must contain only exact package pins")
        pins.append((match.group(1), match.group(2)))
    return pins


def system_packages_disabled(venv):
    config = venv / "pyvenv.cfg"
    if config.is_symlink() or not config.is_file():
        return False
    for line in config.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() == "include-system-site-packages":
            return value.strip().lower() == "false"
    return False


def pins_installed(executable, pins):
    code = "import importlib.metadata,json,re; norm=lambda s:re.sub(r'[-_.]+','-',s).lower(); print(json.dumps({norm(d.metadata['Name']):d.version for d in importlib.metadata.distributions() if d.metadata.get('Name')},sort_keys=True))"
    try:
        versions = json.loads(run([executable, "-c", code], "installed package probe"))
    except Exception:
        return False
    return all(versions.get(re.sub(r"[-_.]+", "-", name).lower()) == version for name, version in pins)


def make_install(project, source, vault, executable):
    files = {}
    mapped_sources = required
    if source == project / ".knowledge/code":
        mapped_sources += site_policy_files
    for relative in mapped_sources:
        path = source / relative
        if path.is_symlink() or not path.is_file() or os.path.realpath(path) != str(path):
            raise RuntimeError(f"mapped source is missing or unsafe: {relative}")
        for parent in path.parents:
            if parent == source:
                break
            if parent.is_symlink():
                raise RuntimeError(f"mapped source traverses symlink: {relative}")
        files[relative] = sha(path.read_bytes())
    return {
        "schema": schema,
        "release": "",
        "project_root": str(project),
        "source_root": str(source),
        "vault": str(vault),
        "db": str(runtime / "data/index.db"),
        "python": str(executable),
        "python_base": host_python,
        "python_version": ".".join(str(part) for part in host_details["version"]),
        "python_abi": host_details["soabi"],
        "files": files,
        "sources": oci_sources(project) if oci_writer(project, source) else None,
    }


def oci_writer(project, source):
    return project == Path("/workspace") and source == Path("/home/ubuntu/.gajaeway/workspace/knowledge")


def spread_chat_id():
    if not spread_chat or not re.fullmatch(r"-?[0-9]{5,20}", spread_chat):
        raise RuntimeError("OCI writer install requires --spread-chat <spread_chat_id>")
    return spread_chat


def oci_sources(project):
    """The canonical Telegram replica plus the recorded-admissions ledger.
    Membership snapshots are derived per launcher operation, never pinned here; the legacy 확산 그룹 DB and X stay unbound."""
    replica = project / "tg/data/tg.db"
    if replica.is_symlink() or not replica.is_file():
        raise RuntimeError(f"OCI Telegram replica is missing or unsafe: {replica}")
    return {
        "telegram": {
            "replica_db": os.path.realpath(replica),
            "duksua_db": None,
            "duksua_chat_id": spread_chat_id(),
            "admissions_file": str(project / ".gjc/knowledge/receipts/telegram-admissions.json"),
        },
        "x": None,
    }


def ensure_admissions(project, initialized):
    """Create the admissions ledger once, at the first install; an existing ledger is never reset, and a missing
    ledger under an initialized release is lost admission evidence, so installation refuses."""
    path = project / ".gjc/knowledge/receipts/telegram-admissions.json"
    for parent in (project / ".gjc", project / ".gjc/knowledge", project / ".gjc/knowledge/receipts"):
        if parent.is_symlink():
            raise RuntimeError(f"admissions path crosses a symlink: {parent}")
    if path.is_symlink():
        raise RuntimeError("admissions ledger cannot be a symlink")
    if path.exists():
        return
    if initialized:
        raise RuntimeError("Telegram admissions ledger is missing under an initialized release; restore it from backup")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(path, canonical({"schema": "knowledge/1", "by_document_id": {}}) + b"\n", 0o600)


def launcher_bytes(install, runtime_path):
    runtime_literal = repr(str(Path(runtime_path).resolve()))
    source_literal = repr(str(Path(install["source_root"]).resolve()))
    bootstrap = (
        "import importlib.util,os,sys;"
        f"K={runtime_literal};P={source_literal};"
        "spec=importlib.util.spec_from_file_location('_knowledge_cli',os.path.join(P,'knowledge.py'));"
        "module=importlib.util.module_from_spec(spec);"
        "sys.modules[spec.name]=module;"
        "spec.loader.exec_module(module);"
        "sys.exit(module.main(sys.argv[1:],runtime=K))"
    )
    return (
        "#!/bin/sh\nset -eu\n"
        f"exec {shlex.quote(install['python'])} -I -c {shlex.quote(bootstrap)} \"$@\"\n"
    ).encode("utf-8")


def crosswalk_anchor(path):
    """The approved crosswalk anchor, exactly the schema's keys and lowercase-hex digests; anything else refuses."""
    anchor = json.loads(Path(path).read_text(encoding="utf-8"))["crosswalk"]
    hexes = lambda value, width: isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{width}}}", value) is not None
    pins = anchor.get("pins")
    if (set(anchor) != {"manifest_sha256", "verifier_version", "pins"} or not hexes(anchor["manifest_sha256"], 64)
            or anchor["verifier_version"] != "crosswalk-proof/1" or not isinstance(pins, dict) or set(pins) != ANCHOR_PINS
            or not all(hexes(pins[k], 40) for k in ("old_commit", "new_tree", "final_tree"))
            or not all(hexes(pins[k], 64) for k in ANCHOR_PINS - {"old_commit", "new_tree", "final_tree", "overlay_exclusions"})
            or not isinstance(pins["overlay_exclusions"], list)
            or not all(isinstance(e, dict) and set(e) == {"path", "reason"} and all(isinstance(v, str) and v for v in e.values())
                       for e in pins["overlay_exclusions"])):
        raise RuntimeError("crosswalk anchor does not match the schema")
    return anchor


EVIDENCE_FILES = {
    "old-overlay.sha256": "old_overlay_sha256", "new-overlay.tsv": "new_overlay_sha256",
    "path-manifest.tsv": "path_manifest_sha256", "original-index.db": "index_sha256",
    "scripts.sha256": "scripts_manifest_sha256", "old-core.py": "old_core_sha256", "old-index.py": "old_index_sha256",
    "migrate.py": "link_rewriter_sha256", "map.py": "path_mapper_sha256", "old.bundle": "old_bundle_sha256",
    "v1.bundle": "v1_bundle_sha256",
}


def verify_crosswalk_evidence(source, pins, anchor_manifest):
    """Verify all frozen inputs against their anchor, including their exact layout."""
    top = {entry.name for entry in source.iterdir()}
    if top != set(EVIDENCE_FILES) | {"old-overlay", "manifest.json"}:
        raise RuntimeError("crosswalk evidence layout does not match the anchor schema")
    manifest = source / "manifest.json"
    if manifest.is_symlink() or not manifest.is_file() or sha(manifest.read_bytes()) != anchor_manifest:
        raise RuntimeError("crosswalk evidence manifest does not match the anchored manifest digest")
    for name, pin in EVIDENCE_FILES.items():
        path = source / name
        if path.is_symlink() or not path.is_file() or sha(path.read_bytes()) != pins[pin]:
            raise RuntimeError(f"crosswalk evidence does not match its pin: {name}")
    heads = run(["git", "bundle", "list-heads", str(source / "old.bundle")], "crosswalk bundle check").split()
    if heads[:1] != [pins["old_commit"]] or len(heads) != 2:
        raise RuntimeError("crosswalk bundle does not hold exactly the pinned old commit")
    v1_heads = run(["git", "bundle", "list-heads", str(source / "v1.bundle")], "V1 bundle check").split()
    if len(v1_heads) != 2 or not re.fullmatch(r"[0-9a-f]{40}", v1_heads[0]) or v1_heads[1] != "refs/crosswalk/v1":
        raise RuntimeError("V1 bundle does not hold exactly the final candidate head")
    listed = {}
    for line in (source / "old-overlay.sha256").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        listed[relative.removeprefix("./")] = digest
    overlay = source / "old-overlay"
    present = {str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file() or p.is_symlink()}
    if present != set(listed) or any((overlay / r).is_symlink() or sha((overlay / r).read_bytes()) != d
                                     for r, d in listed.items()):
        raise RuntimeError("crosswalk old overlay does not match old-overlay.sha256")
def stage_crosswalk_evidence(source, pins, anchor_manifest):
    verify_crosswalk_evidence(source, pins, anchor_manifest)
    if stage_evidence.exists() or stage_evidence.is_symlink() or backup_evidence.exists() or backup_evidence.is_symlink():
        raise RuntimeError("stale crosswalk evidence artifacts require review")
    shutil.copytree(source, stage_evidence, symlinks=False)
    verify_crosswalk_evidence(stage_evidence, pins, anchor_manifest)
    for path in sorted(stage_evidence.rglob("*"), reverse=True):
        path.chmod(0o700 if path.is_dir() else 0o400)
    stage_evidence.chmod(0o700)


def release_values(install):
    identity = dict(install)
    identity.pop("release")
    install["release"] = "knowledge-" + sha(canonical(identity))[:16]
    manifest = sha(canonical(install))
    same_release = prior["manifest_sha256"] == manifest
    epoch = prior["epoch"] if same_release or prior["release"] == "uninitialized" else prior["epoch"] + 1
    return {
        "schema": schema,
        "release": install["release"],
        "epoch": epoch,
        "phase": "staged",
        "manifest_sha256": manifest,
    }, manifest


def probe(install, executable):
    if stage_install.exists():
        shutil.rmtree(stage_install)
    staged_project = stage_install / "project"
    staged_source = staged_project / "oci-gajaeway/knowledge"
    staged_runtime = staged_project / "var/knowledge/runtime"
    for relative in install["files"]:
        target = staged_source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / relative, target)
    candidate = dict(
        install,
        project_root=str(staged_project),
        source_root=str(staged_source),
        db=str(staged_runtime / "data/index.db"),
        files={
            relative: sha((staged_source / relative).read_bytes())
            for relative in install["files"]
        },
    )
    # the source/import probe runs without crosswalk evidence; the anchored release is verified by Core under its lease
    candidate.pop("crosswalk", None)
    probe_state, _ = release_values(candidate)
    staged_runtime.mkdir(parents=True, mode=0o700)
    (staged_runtime / "state").mkdir(mode=0o700)
    atomic_write(staged_runtime / "install.json", canonical(candidate) + b"\n")
    atomic_write(staged_runtime / "state/release.json", canonical(dict(probe_state, phase="active")) + b"\n")
    (staged_runtime / "bin").mkdir(mode=0o700)
    atomic_write(staged_runtime / "bin/knowledge", launcher_bytes(candidate, staged_runtime), 0o755)
    run([str(staged_runtime / "bin/knowledge"), "inventory", "--json"], "installed command source/import probe")
    fts_probe = "import sqlite3; c=sqlite3.connect(':memory:'); c.execute(\"CREATE VIRTUAL TABLE release_probe USING fts5(value, tokenize='trigram')\"); c.execute(\"INSERT INTO release_probe VALUES ('knowledge runtime probe')\"); assert c.execute(\"SELECT count(*) FROM release_probe WHERE value MATCH 'runtime'\").fetchone()[0]==1; c.close()"
    run([executable, "-I", "-c", fts_probe], "SQLite FTS5 trigram probe")
    run([str(staged_runtime / "bin/knowledge"), "--help"], "knowledge launcher entrypoint probe")


def write_state(value):
    atomic_write(state_path, canonical(value) + b"\n")


if staged_only:
    expected = ("/workspace", "/home/ubuntu/.gajaeway/workspace/knowledge", "/workspace/opt/knowledge", "/workspace/Personal-Vault")
    if tuple(os.path.realpath(value) for value in (project_arg, source_arg, runtime_arg, vault_arg)) != expected:
        raise SystemExit("staged OCI knowledge roots do not match the approved layout")
    if any(path.exists() or path.is_symlink() for path in (state_path, install_path, launcher_path)):
        raise SystemExit("staged OCI install requires an uninitialized runtime")
    for path in (runtime / "data/index.db", Path(project_arg) / ".gjc/knowledge/receipts/telegram-admissions.json"):
        if path.is_symlink() or not path.is_file():
            raise SystemExit("staged OCI install requires imported provenance and admissions")

try:
    if runtime.is_symlink():
        raise RuntimeError("runtime root cannot be a symlink")
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime = runtime.resolve()
    state_dir = runtime / "state"
    state_path = state_dir / "release.json"
    install_path = runtime / "install.json"
    launcher_path = runtime / "bin/knowledge"
    requirements_state = state_dir / "requirements.sha256"
    venv_path = runtime / "venv"
    python_path = venv_path / "bin/python"
    stage_venv = runtime / f".venv-stage-{os.getpid()}"
    backup_venv = runtime / f".venv-backup-{os.getpid()}"
    stage_install = runtime / f".install-check-{os.getpid()}"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (runtime / "bin").mkdir(parents=True, exist_ok=True, mode=0o700)
    (runtime / "data").mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = runtime / "writer.lock"
    if lock_path.is_symlink():
        raise RuntimeError("writer lock cannot be a symlink")
    lock_file = open(lock_path, "a+b")
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    if os.path.lexists(hold_path):
        if hold_path.is_symlink() or not hold_path.is_file() or stat.S_IMODE(hold_path.stat().st_mode) != 0o400:
            raise RuntimeError("unsafe release hold")
        hold = json.loads(hold_path.read_text())
        if (hold.get("schema") != "knowledge-release-hold/1" or "installer-stage" not in hold.get("allow", [])
                or not hold_release or hold.get("release_id") != hold_release):
            raise RuntimeError("installer-stage not admitted under release hold")
        staged_only = True
    elif hold_release:
        raise RuntimeError("release id requires a matching release hold")

    prior = {
        "schema": schema, "release": "uninitialized", "epoch": 1,
        "phase": "quiescing", "manifest_sha256": "0" * 64,
    }
    if state_path.exists():
        if state_path.is_symlink():
            raise RuntimeError("release state cannot be a symlink")
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        if (
            not isinstance(saved_state, dict)
            or saved_state.get("schema") != schema
            or not isinstance(saved_state.get("release"), str)
            or not saved_state["release"]
            or not isinstance(saved_state.get("epoch"), int)
            or isinstance(saved_state.get("epoch"), bool)
            or saved_state["epoch"] < 1
            or not re.fullmatch(r"[0-9a-f]{64}", str(saved_state.get("manifest_sha256", "")))
        ):
            raise RuntimeError("existing release state is invalid")
        prior = saved_state
    old_install = snapshot(install_path)
    old_launcher = snapshot(launcher_path)
    old_requirements_state = snapshot(requirements_state)
    if old_install is not None:
        old_document = json.loads(old_install[0].decode("utf-8"))
        if (
            not isinstance(old_document, dict)
            or old_document.get("release") != prior["release"]
            or sha(canonical(old_document)) != prior["manifest_sha256"]
            or old_launcher is None
        ):
            raise RuntimeError("existing install/launcher drifted from its release state")
        expected_launcher = launcher_bytes(old_document, runtime)
        if old_launcher[0] != expected_launcher:
            raise RuntimeError("existing knowledge launcher drifted")
    elif old_launcher is not None or prior["release"] != "uninitialized":
        raise RuntimeError("existing runtime release is incomplete")
    readiness_path = state_dir / "install-readiness.json"
    if readiness_path.is_symlink():
        raise RuntimeError("installer readiness receipt cannot be a symlink")
    if readiness_path.exists():
        readiness_path.unlink()
        directory = os.open(state_dir, os.O_RDONLY)
        os.fsync(directory)
        os.close(directory)
    write_state(dict(prior, phase="quiescing"))

    project_root = Path(project_arg).resolve(strict=True)
    source_root = Path(source_arg).resolve(strict=True)
    vault_root = Path(vault_arg).resolve(strict=True)
    if not project_root.is_dir() or not source_root.is_dir() or not vault_root.is_dir():
        raise RuntimeError("project, source, or vault root is not a directory")
    allowed = {
        (project_root / "oci-gajaeway/knowledge", project_root / "var/knowledge/runtime"),
        (project_root / ".knowledge/code", project_root / ".knowledge"),
    }
    if project_root == Path("/workspace"):   # OCI writer runtime (owner 2026-11-06): gajae-way knowledge source
        allowed.add((Path("/home/ubuntu/.gajaeway/workspace/knowledge"), project_root / "opt/knowledge"))
    if (source_root, runtime.resolve()) not in allowed:
        raise RuntimeError("project, source, and runtime roots do not match an approved layout")
    if staged_only and not os.path.lexists(hold_path) and (source_root != Path("/home/ubuntu/.gajaeway/workspace/knowledge") or vault_root != project_root / "Personal-Vault"):
        raise RuntimeError("staged OCI knowledge roots do not match the approved layout")
    if staged_only and oci_writer(project_root, source_root):
        ensure_admissions(project_root, True)
    elif oci_writer(project_root, source_root):
        ensure_admissions(project_root, False)
    requirements = source_root / "requirements-knowledge.txt"
    if requirements.is_symlink() or not requirements.is_file():
        raise RuntimeError("pinned knowledge requirements are missing or unsafe")
    requirements = requirements.resolve(strict=True)
    pins = pins_from(requirements)
    host_python = shutil.which("python3")
    if host_python is None:
        raise RuntimeError("host python3 is unavailable")
    host_python = os.path.realpath(host_python)
    host_details = python_details(host_python)
    requirements_hash = sha(requirements.read_bytes())
    installed_requirements_hash = (
        old_requirements_state[0].decode("ascii").strip()
        if old_requirements_state is not None else None
    )
    venv_valid = (
        python_path.is_file()
        and not venv_path.is_symlink()
        and system_packages_disabled(venv_path)
        and installed_requirements_hash == requirements_hash
    )
    if venv_valid:
        try:
            actual = python_details(str(python_path))
            venv_valid = actual == host_details and pins_installed(str(python_path), pins)
        except Exception:
            venv_valid = False

    if not venv_valid:
        if stage_venv.exists() or stage_venv.is_symlink() or backup_venv.exists() or backup_venv.is_symlink():
            raise RuntimeError("stale staged runtime artifacts require review")
        created_venv = True
        run([host_python, "-m", "venv", str(stage_venv)], "knowledge venv creation")
        stage_python = stage_venv / "bin/python"
        if not system_packages_disabled(stage_venv):
            raise RuntimeError("new venv enables system packages")
        run([str(stage_python), "-m", "pip", "install", "--no-deps", "--disable-pip-version-check", "--no-input", "-r", str(requirements)], "knowledge requirements install")
        if python_details(str(stage_python)) != host_details or not pins_installed(str(stage_python), pins):
            raise RuntimeError("new venv does not match host python3 and pinned requirements")
        probe(make_install(project_root, source_root, vault_root, stage_python), str(stage_python))
        if venv_path.exists() or venv_path.is_symlink():
            if venv_path.is_symlink() or not venv_path.is_dir():
                raise RuntimeError("existing venv is not a regular directory")
            os.replace(venv_path, backup_venv)
        os.replace(stage_venv, venv_path)
        replaced_venv = True

    install = make_install(project_root, source_root, vault_root, python_path)
    if anchor_arg:
        if not hold_release or not os.path.lexists(hold_path):
            raise RuntimeError("crosswalk anchor requires a matching release hold")
        install["crosswalk"] = crosswalk_anchor(anchor_arg)
        install["crosswalk"]["release_id"] = hold_release
        stage_crosswalk_evidence(Path(evidence_arg), install["crosswalk"]["pins"],
                                 install["crosswalk"]["manifest_sha256"])
    staged_state, manifest = release_values(install)
    launcher = launcher_bytes(install, runtime)
    probe(install, str(python_path))

    activation_started = True
    write_state(staged_state)
    if anchor_arg:
        if evidence_target.is_symlink():
            raise RuntimeError("crosswalk evidence target cannot be a symlink")
        if evidence_target.exists():
            os.replace(evidence_target, backup_evidence)
            evidence_backed_up = True
        os.replace(stage_evidence, evidence_target)
        evidence_replaced = True
        verify_crosswalk_evidence(evidence_target, install["crosswalk"]["pins"], install["crosswalk"]["manifest_sha256"])
    atomic_write(install_path, canonical(install) + b"\n")
    atomic_write(launcher_path, launcher, 0o755)
    atomic_write(requirements_state, (requirements_hash + "\n").encode("ascii"))
    # readiness runs while the release is still staged: only the staged-validation lease is admitted, so no
    # ordinary writer can change the vault before every probe passes; activation is the last step
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    try:
        def run_json(arguments, label):
            try:
                result = json.loads(run([str(launcher_path), *arguments], label))
            except json.JSONDecodeError:
                raise RuntimeError(f"{label} returned invalid JSON") from None
            if not isinstance(result, dict):
                raise RuntimeError(f"{label} returned invalid JSON")
            return result

        refreshed = run_json(["refresh", "--json", "--staged-validation"], "real binding refresh")
        if (
            refreshed.get("status") != "refreshed"
            or refreshed.get("release") != install["release"]
            or not (runtime / "data/index.db").is_file()
            or (runtime / "data/index.db").is_symlink()
        ):
            raise RuntimeError("real binding refresh returned an invalid release or index")
        searched = run_json(
            ["search", "evidence", "probe", "--json", "--staged-validation"],
            "real binding evidence search",
        )
        if (
            searched.get("release") != install["release"]
            or searched.get("purpose") != "evidence"
            or not isinstance(searched.get("results"), list)
        ):
            raise RuntimeError("real binding evidence search returned an invalid release")
        covered = run_json(["coverage", "--json", "--staged-validation"], "real binding coverage probe")
        if (
            covered.get("release") != install["release"]
            or not isinstance(covered.get("coverage"), dict)
        ):
            raise RuntimeError("real binding coverage returned an invalid release")
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    write_state(staged_state)
    if os.path.lexists(hold_path):
        if hold_path.is_symlink() or not hold_path.is_file() or json.loads(hold_path.read_text()).get("release_id") != hold_release:
            raise RuntimeError("release hold changed during installer readiness")
        readiness = {"schema": "knowledge-install-readiness/1", "release_id": hold_release,
                     "release": install["release"], "manifest_sha256": manifest, "epoch": staged_state["epoch"]}
        atomic_write(readiness_path, canonical(readiness) + b"\n", 0o400)
        if readiness_path.read_bytes() != canonical(readiness) + b"\n":
            raise RuntimeError("installer readiness receipt readback failed")
    # a crosswalk-anchored release is a migration maintenance release: it stays staged for the migration lease
    activate = not staged_only and not anchor_arg and not os.path.lexists(runtime / "release-hold.json")
    if activate:
        write_state(dict(staged_state, phase="active"))
    if backup_venv.exists():
        shutil.rmtree(backup_venv)
    if evidence_backed_up:
        shutil.rmtree(backup_evidence)
    print(f"knowledge runtime {'active' if activate else 'staged'}: {install['release']} ({manifest})")
except Exception as exc:
    if evidence_replaced or evidence_backed_up:
        try:
            if evidence_replaced:
                shutil.rmtree(evidence_target)
            if evidence_backed_up:
                os.replace(backup_evidence, evidence_target)
        except Exception as restore_error:
            print(f"crosswalk evidence restore failed: {type(restore_error).__name__}", file=sys.stderr)
    if activation_started:
        for path, previous in (
            (install_path, old_install), (launcher_path, old_launcher),
            (requirements_state, old_requirements_state),
        ):
            try:
                restore(path, previous)
            except Exception as restore_error:
                print(f"knowledge runtime restore failed: {type(restore_error).__name__}", file=sys.stderr)
    if replaced_venv:
        try:
            if venv_path.exists():
                shutil.rmtree(venv_path)
            if backup_venv.exists():
                os.replace(backup_venv, venv_path)
        except Exception as restore_error:
            print(f"knowledge venv restore failed: {type(restore_error).__name__}", file=sys.stderr)
    elif created_venv and stage_venv.exists():
        shutil.rmtree(stage_venv, ignore_errors=True)
    try:
        if not runtime.is_symlink() and state_path.exists() and not state_path.is_symlink():
            fallback = {
                "schema": schema, "release": "uninitialized", "epoch": 1,
                "manifest_sha256": "0" * 64,
            }
            atomic_write(state_path, canonical(dict(prior or fallback, phase="blocked")) + b"\n")
    except Exception as state_error:
        print(f"knowledge release state could not be blocked: {type(state_error).__name__}", file=sys.stderr)
    print(f"knowledge runtime blocked: {exc}", file=sys.stderr)
    sys.exit(1)
finally:
    if stage_evidence.exists():
        shutil.rmtree(stage_evidence, ignore_errors=True)
    if stage_install.exists():
        shutil.rmtree(stage_install, ignore_errors=True)
    if lock_file is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()
PY
}

hold_validator_source() {
  cat <<'PY'
import datetime, json, re, stat
def expected_hold_allow(path):
    return {"/workspace/opt/knowledge/release-hold.json": ["crosswalk", "installer-stage"],
            "/home/ubuntu/quartz-site/.knowledge/release-hold.json": ["installer-stage", "site-release"]}.get(str(path))
def validate_hold(path):
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o400:
        raise ValueError("unsafe release hold")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate release hold key")
            result[key] = value
        return result
    record = json.loads(path.read_text(), object_pairs_hook=pairs)
    if (not isinstance(record, dict) or set(record) != {"schema", "release_id", "held_at", "allow"}
            or record["schema"] != "knowledge-release-hold/1"
            or not isinstance(record["release_id"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", record["release_id"])
            or not isinstance(record["held_at"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", record["held_at"])
            or not isinstance(record["allow"], list) or any(not isinstance(x, str) or not re.fullmatch(r"[a-z][a-z-]*", x) for x in record["allow"])
            or record["allow"] != sorted(set(record["allow"]))):
        raise ValueError("invalid release hold schema")
    parsed = datetime.datetime.fromisoformat(record["held_at"][:-1] + "+00:00")
    if parsed.utcoffset() != datetime.timedelta(0):
        raise ValueError("release hold timestamp is not UTC")
    expected = expected_hold_allow(path)
    if expected is not None and record["allow"] != expected:
        raise ValueError("release hold allow list does not match runtime")
    return record
PY
}

knowledge_hold_status() {
  python3 - "$(hold_validator_source)" "$@" <<'PY'
import json, os, stat, sys
from pathlib import Path
exec(sys.argv.pop(1))
paths = [Path(value) / "release-hold.json" for value in sys.argv[1:]]
present = [path for path in paths if os.path.lexists(path)]
if any(path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o400 for path in present):
    raise SystemExit("unsafe release hold")
if not present:
    print("none")
elif present == paths[:len(present)]:
    data = present[0].read_bytes()
    record = validate_hold(present[0])
    other = [validate_hold(path) for path in present]
    if any(any(item[key] != record[key] for key in ("schema", "release_id", "held_at")) for item in other):
        raise SystemExit("release hold pair mismatch")
    print("paired" if len(present) == len(paths) else "site-only")
else:
    raise SystemExit("invalid release hold order")
PY
}

mac_launchagent_state() {
  python3 - "$(hold_validator_source)" "$@" <<'PY'
import hashlib, json, os, re, subprocess, sys
from pathlib import Path
exec(sys.argv.pop(1))

action, runtime_arg, release_id, home, uid = sys.argv[1:]
runtime = Path(runtime_arg)
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", release_id):
    raise SystemExit("invalid release id")
snapshot = runtime / "state" / ("launchagents-hold-" + release_id + ".json")
progress_path = runtime / "state" / ("launchagents-reopen-" + release_id + ".json")
labels = ["io.seoyu.ops-status", "io.seoyu.seoyu-backup", "io.seoyu.ops-maintain",
          "io.seoyu.ops-inventory", "io.seoyu.efforts-usage",
          "io.seoyu.efforts-sessions", "io.seoyu.ops-search", "io.seoyu.sources-youtube",
          "io.seoyu.sb-publish"]
if action == "reopen" and os.path.lexists(snapshot):
    if snapshot.is_symlink() or not snapshot.is_file():
        raise SystemExit("unsafe launchagent hold snapshot")
    saved = json.loads(snapshot.read_text())
    disabled, held, digests = (saved.get(key) for key in ("disabled", "loaded", "digests"))
    if (not all(isinstance(item, dict) for item in (disabled, held, digests))
            or not disabled or set(disabled) != set(held) or set(disabled) != set(digests)
            or set(disabled) != set(labels)
            or any(not isinstance(label, str) or not re.fullmatch(r"com\.sskys\.[A-Za-z0-9.-]+", label) for label in disabled)
            or any(value is not None and not isinstance(value, bool) for value in disabled.values())
            or any(not isinstance(value, bool) for value in held.values())
            or any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)) for value in digests.values())):
        raise SystemExit("invalid launchagent hold snapshot labels")
    labels = sorted(disabled)
domain = "gui/" + uid
def run(*args, check=True):
    return subprocess.run(["launchctl", *args], text=True, capture_output=True, check=check)
def mask():
    result = run("print-disabled", domain).stdout
    if "{" not in result or "}" not in result:
        raise RuntimeError("launchagent enable mask is unreadable")
    values = {}
    for label in labels:
        match = re.search(r'"' + re.escape(label) + r'"\s*=>\s*(true|false)\b', result)
        values[label] = None if match is None else match.group(1) == "true"
    return values
def loaded(label):
    return run("print", domain + "/" + label, check=False).returncode == 0
def digest(label):
    path = Path(home) / "Library/LaunchAgents" / (label + ".plist")
    if path.is_symlink():
        raise RuntimeError("launchagent plist is a symlink: " + label)
    if not path.exists():
        return None
    if not path.is_file():
        raise RuntimeError("launchagent plist is not a file: " + label)
    return hashlib.sha256(path.read_bytes()).hexdigest()
if action == "reopen" and not os.path.lexists(runtime / "release-hold.json"):
    receipt = runtime / "state/last-reopen.json"
    if receipt.is_symlink() or not receipt.is_file() or json.loads(receipt.read_text()).get("release_id") != release_id:
        raise SystemExit("launchagent reopen requires matching reopen receipt")
    raise SystemExit(0)
run("print", domain)
if snapshot.is_symlink():
    raise SystemExit("unsafe launchagent hold snapshot")
if action == "hold":
    if snapshot.exists():
        existing = json.loads(snapshot.read_text())
        if existing.get("release_id") != release_id:
            raise SystemExit("another launchagent hold snapshot exists")
        raise SystemExit(0)
    record = {"schema": "launchagents-hold/1", "release_id": release_id,
              "disabled": mask(), "loaded": {label: loaded(label) for label in labels},
              "digests": {label: digest(label) for label in labels}}
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())
    fd = os.open(snapshot.parent, os.O_RDONLY); os.fsync(fd); os.close(fd)
elif action == "reopen":
    if not snapshot.is_file():
        raise SystemExit("launchagent hold snapshot missing")
    record = json.loads(snapshot.read_text())
    # A hold records the exact launchagent roster.
    recorded = record.get("digests")
    if not isinstance(recorded, dict) or set(recorded) != set(labels):
        raise SystemExit("launchagent hold snapshot labels are invalid")
    labels = sorted(recorded)
    hold_path = runtime / "release-hold.json"
    state_path = runtime / "state/release.json"
    install_path = runtime / "install.json"
    for path in (hold_path, state_path, install_path):
        if path.is_symlink() or not path.is_file():
            raise SystemExit("launchagent reopen requires a held runtime")
    hold = validate_hold(hold_path)
    state = json.loads(state_path.read_text())
    install = json.loads(install_path.read_text())
    encoded = json.dumps(install, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if (hold.get("release_id") != release_id or hold.get("schema") != "knowledge-release-hold/1"
            or state.get("release") != install.get("release") or state.get("manifest_sha256") != hashlib.sha256(encoded).hexdigest()
            or state.get("phase") not in ("active", "staged")):
        raise SystemExit("launchagent reopen runtime identity mismatch")
    if state["phase"] == "staged":
        readiness = runtime / "state/install-readiness.json"
        if readiness.is_symlink() or not readiness.is_file() or json.loads(readiness.read_text()) != {
                "schema": "knowledge-install-readiness/1", "release_id": release_id, "release": state["release"],
                "manifest_sha256": state["manifest_sha256"], "epoch": state.get("epoch")}:
            raise SystemExit("launchagent reopen requires installer readiness")
    if (record.get("schema") != "launchagents-hold/1" or record.get("release_id") != release_id
            or set(record.get("disabled", {})) != set(labels) or set(record.get("loaded", {})) != set(labels)
            or set(record.get("digests", {})) != set(labels)
            or mask() != record["disabled"]):
        raise SystemExit("launchagent hold state or enable mask changed")
    for label in labels:
        if not record["loaded"][label] and loaded(label):
            raise SystemExit("previously unloaded launchagent became loaded: " + label)
    if progress_path.is_symlink():
        raise SystemExit("unsafe launchagent reopen progress")
    snapshot_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    if progress_path.exists():
        progress = json.loads(progress_path.read_text())
        if (set(progress) != {"schema", "release_id", "snapshot_sha256", "labels"}
                or progress["schema"] != "launchagents-reopen/1" or progress["release_id"] != release_id
                or progress["snapshot_sha256"] != snapshot_hash or not isinstance(progress["labels"], dict)
                or not set(progress["labels"]) <= set(labels)):
            raise SystemExit("launchagent reopen progress mismatch")
    else:
        progress = {"schema": "launchagents-reopen/1", "release_id": release_id,
                    "snapshot_sha256": snapshot_hash, "labels": {}}
    def save_progress():
        data = json.dumps(progress, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        temporary = progress_path.with_name(f".{progress_path.name}.{os.getpid()}")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data); stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, progress_path)
            fd = os.open(progress_path.parent, os.O_RDONLY); os.fsync(fd); os.close(fd)
        finally:
            if temporary.exists():
                temporary.unlink()
    for label in labels:
        if not record["loaded"][label]:
            continue
        entry = progress["labels"].get(label)
        if entry is not None:
            if not isinstance(entry, dict) or set(entry) != {"state", "digest"} or entry["state"] not in ("starting", "done") or entry["digest"] != digest(label):
                raise SystemExit("launchagent reopen progress or bytes changed: " + label)
            if entry["state"] == "starting":
                raise SystemExit("launchagent start outcome uncertain, reconcile before retry: " + label)
            if not loaded(label):
                raise SystemExit("completed launchagent is no longer loaded: " + label)
            continue
        if not loaded(label) or digest(label) != record["digests"][label]:
            current_digest = digest(label)
            if current_digest is None:
                raise SystemExit("launchagent definition missing: " + label)
            progress["labels"][label] = {"state": "starting", "digest": current_digest}
            save_progress()
            if loaded(label):
                run("bootout", domain + "/" + label)
            run("bootstrap", domain, str(Path(home) / "Library/LaunchAgents" / (label + ".plist")))
            if not loaded(label) or digest(label) != current_digest or mask() != record["disabled"]:
                raise SystemExit("launchagent bootstrap readback mismatch: " + label)
            progress["labels"][label]["state"] = "done"
            save_progress()
    if mask() != record["disabled"] or any(loaded(label) != record["loaded"][label] for label in labels):
        raise SystemExit("launchagent restore readback mismatch")
else:
    raise SystemExit("invalid launchagent action")
PY
}

hold_knowledge_runtime() {
  python3 - "$(hold_validator_source)" "$@" <<'PY'
import contextlib, datetime, fcntl, json, os, re, stat, sys
from pathlib import Path
exec(sys.argv.pop(1))
release_id, allowed, *runtime_args = sys.argv[1:]
runtimes = list(map(Path, runtime_args))
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", release_id):
    raise SystemExit("invalid release id")
allow_lists = [part.split(",") if part else [] for part in allowed.split("|")]
if len(allow_lists) == 1 and len(runtimes) > 1:
    allow_lists *= len(runtimes)
if len(allow_lists) != len(runtimes) or any(items != sorted(set(items)) or any(not re.fullmatch(r"[a-z][a-z-]*", item) for item in items) for items in allow_lists):
    raise SystemExit("invalid release hold allow list")
for runtime, items in zip(runtimes, allow_lists):
    expected = expected_hold_allow(runtime / "release-hold.json")
    if expected is not None and items != expected:
        raise SystemExit("release hold allow list does not match runtime")
for runtime in runtimes:
    lock = runtime / "writer.lock"
    if runtime.is_symlink() or not runtime.is_dir() or lock.is_symlink() or not lock.is_file():
        raise SystemExit("unsafe or uninitialized knowledge runtime")
record = {"schema": "knowledge-release-hold/1", "release_id": release_id,
          "held_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")}
with contextlib.ExitStack() as stack:
    if Path("/home/ubuntu/quartz-site/.knowledge") in runtimes:
        fd = os.open("/home/ubuntu/sb-site/.site.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        stream = stack.enter_context(os.fdopen(fd, "r+"))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SystemExit("unsafe site lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
    for runtime in runtimes:
        if runtime == Path(os.environ["SEOYU_ROOT"]) / "var/knowledge/runtime":
            daily = runtime / "daily.lock"
            if daily.is_symlink():
                raise SystemExit("unsafe daily lock")
            stream = stack.enter_context(daily.open("a+b"))
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    for runtime in runtimes:
        if runtime == Path("/workspace/opt/knowledge"):
            capture = runtime / "capture.lock"
            if capture.is_symlink():
                raise SystemExit("unsafe capture lock")
            stream = stack.enter_context(capture.open("a+b"))
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    for runtime in sorted(runtimes):
        stream = stack.enter_context((runtime / "writer.lock").open("r+b"))
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    existing = [runtime / "release-hold.json" for runtime in runtimes if os.path.lexists(runtime / "release-hold.json")]
    if existing:
        if existing != [runtime / "release-hold.json" for runtime in runtimes[:len(existing)]]:
            raise SystemExit("release hold pair is in an invalid order")
        if any(path.is_symlink() or not path.is_file() for path in existing):
            raise SystemExit("unsafe existing hold")
        previous = validate_hold(existing[0])
        record["held_at"] = previous["held_at"]
        for i, path in enumerate(existing):
            item = validate_hold(path)
            if item != dict(record, allow=allow_lists[i]):
                raise SystemExit("existing release hold does not match")
    for i in range(len(existing), len(runtimes)):
        runtime = runtimes[i]
        path = runtime / "release-hold.json"
        data = json.dumps(dict(record, allow=allow_lists[i]), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        temporary = runtime / (".release-hold-" + os.urandom(12).hex())
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        try:
            with os.fdopen(fd, "wb") as out:
                os.fchmod(out.fileno(), 0o400)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if os.path.lexists(path):
                raise RuntimeError("release hold appeared during publication")
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
        directory = os.open(runtime, os.O_RDONLY)
        os.fsync(directory)
        os.close(directory)
    if any(validate_hold(runtime / "release-hold.json") != dict(record, allow=allow_lists[i]) for i, runtime in enumerate(runtimes)):
        raise RuntimeError("hold readback mismatch")
PY
}

reopen_knowledge_runtime() {
  python3 - "$(hold_validator_source)" "$@" <<'PY'
import contextlib, fcntl, hashlib, json, os, re, sys
from pathlib import Path
exec(sys.argv.pop(1))

release_id, *runtime_args = sys.argv[1:]
runtimes = list(map(Path, runtime_args))
for runtime in runtimes:
    for path in (runtime / "state/release.json", runtime / "install.json", runtime / "writer.lock"):
        if path.is_symlink() or not path.is_file():
            raise SystemExit("release reopen refused: missing or unsafe runtime file")
with contextlib.ExitStack() as stack:
    for runtime in runtimes:
        if runtime == Path(os.environ["SEOYU_ROOT"]) / "var/knowledge/runtime":
            daily = runtime / "daily.lock"
            if daily.is_symlink():
                raise SystemExit("unsafe daily lock")
            stream = stack.enter_context(daily.open("a+b"))
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    for runtime in runtimes:
        if runtime == Path("/workspace/opt/knowledge"):
            capture = runtime / "capture.lock"
            if capture.is_symlink():
                raise SystemExit("unsafe capture lock")
            stream = stack.enter_context(capture.open("a+b"))
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    for runtime in sorted(runtimes):
        stream = stack.enter_context((runtime / "writer.lock").open("r+b"))
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    canonical = lambda value: json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    validated = []
    existing = [runtime / "release-hold.json" for runtime in runtimes if os.path.lexists(runtime / "release-hold.json")]
    if not existing:
        for runtime in runtimes:
            receipt = runtime / "state/last-reopen.json"
            state = json.loads((runtime / "state/release.json").read_text())
            if receipt.is_symlink() or not receipt.is_file() or json.loads(receipt.read_text()).get("release_id") != release_id or state.get("phase") != "active":
                raise SystemExit("release reopen refused: no matching reopen receipt")
        raise SystemExit(0)
    if existing != [runtime / "release-hold.json" for runtime in runtimes[:len(existing)]]:
        raise SystemExit("release reopen refused: invalid hold pair")
    if any(hold.is_symlink() or not hold.is_file() for hold in existing):
        raise SystemExit("release reopen refused: unsafe hold")
    for runtime in runtimes:
        hold = runtime / "release-hold.json"
        state_path = runtime / "state/release.json"
        install_path = runtime / "install.json"
        record = validate_hold(existing[0])
        state = json.loads(state_path.read_text())
        install = json.loads(install_path.read_text())
        if (set(record) != {"schema", "release_id", "held_at", "allow"}
                or record["schema"] != "knowledge-release-hold/1" or record["release_id"] != release_id
                or not isinstance(record["allow"], list) or not all(isinstance(x, str) for x in record["allow"])
                or not isinstance(record["held_at"], str) or not record["held_at"].endswith("Z")
                or state.get("phase") not in ("active", "staged") or state.get("release") != install.get("release")
                or state.get("manifest_sha256") != hashlib.sha256(canonical(install)).hexdigest()):
            raise SystemExit("release reopen refused: identity or staged state mismatch")
        if state["phase"] == "staged":
            readiness = runtime / "state/install-readiness.json"
            if readiness.is_symlink() or not readiness.is_file():
                raise SystemExit("release reopen refused: installer readiness receipt missing")
            receipt = json.loads(readiness.read_text())
            if receipt != {"schema": "knowledge-install-readiness/1", "release_id": release_id,
                           "release": state["release"], "manifest_sha256": state["manifest_sha256"], "epoch": state.get("epoch")}:
                raise SystemExit("release reopen refused: installer readiness receipt mismatch")
        if hold in existing:
            item = validate_hold(hold)
            if any(item[key] != record[key] for key in ("schema", "release_id", "held_at")):
                raise SystemExit("release hold pair mismatch")
        validated.append((runtime, hold, state_path, state))
    for runtime, hold, state_path, state in validated:
        state["phase"] = "active"
        temporary = state_path.with_name(f".release-reopen-{os.getpid()}")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(canonical(state) + b"\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, state_path)
        directory = os.open(state_path.parent, os.O_RDONLY)
        os.fsync(directory)
        os.close(directory)
        receipt = state_path.parent / "last-reopen.json"
        temporary = state_path.parent / f".reopen-receipt-{os.getpid()}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(fd, "wb") as out:
            out.write(canonical({"schema": "knowledge-reopen/1", "release_id": release_id,
                                 "release": state["release"], "manifest_sha256": state["manifest_sha256"]}) + b"\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, receipt)
        directory = os.open(state_path.parent, os.O_RDONLY)
        os.fsync(directory)
        os.close(directory)
    removed = []
    try:
        for runtime, hold, _, _ in reversed(validated):
            if hold not in existing:
                continue
            data = hold.read_bytes()
            hold.unlink()
            removed.append((hold, data))
            directory = os.open(runtime, os.O_RDONLY)
            os.fsync(directory)
            os.close(directory)
        if any(os.path.lexists(hold) for _, hold, _, _ in validated):
            raise RuntimeError("release hold removal readback failed")
    except Exception:
        for hold, data in removed:
            temporary = hold.parent / (".release-hold-" + os.urandom(12).hex())
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
            try:
                with os.fdopen(fd, "wb") as out:
                    os.fchmod(out.fileno(), 0o400)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                if os.path.lexists(hold):
                    raise RuntimeError("release hold appeared during restore")
                os.replace(temporary, hold)
                directory = os.open(hold.parent, os.O_RDONLY); os.fsync(directory); os.close(directory)
            finally:
                if temporary.exists():
                    temporary.unlink()
        raise
PY
}

quiesce_knowledge_runtime() {
  python3 - "$1" "${2:-1800}" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import sys

runtime = Path(os.path.abspath(sys.argv[1]))
state_path = runtime / "state/release.json"
if runtime.is_symlink():
    raise SystemExit("knowledge runtime root cannot be a symlink")
if not state_path.exists():
    raise SystemExit(0)
if state_path.is_symlink():
    raise SystemExit("knowledge release state cannot be a symlink")
lock_path = runtime / "writer.lock"
if lock_path.is_symlink():
    raise SystemExit("knowledge writer lock cannot be a symlink")
import signal
import time

DRAIN_SECONDS = int(sys.argv[2])


def drain_timeout(_signum, _frame):
    raise TimeoutError


with open(lock_path, "a+b") as lock:
    # an in-flight writer (a site build takes 10-20 minutes) finishes under its own lease; wait for it, bounded
    signal.signal(signal.SIGALRM, drain_timeout)
    signal.alarm(DRAIN_SECONDS)
    started = time.monotonic()
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    except TimeoutError:
        raise SystemExit(f"knowledge writer has not drained within {DRAIN_SECONDS}s")
    finally:
        signal.alarm(0)
    if time.monotonic() - started > 1:
        print(f"knowledge writer drained after {int(time.monotonic() - started)}s", file=sys.stderr)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("phase") not in {"active", "quiescing", "blocked", "staged"}:
        raise SystemExit("knowledge release state is invalid")
    state["phase"] = "quiescing"
    temporary = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, state_path)
PY
}

block_knowledge_runtime() {
  python3 - "$1" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import sys

runtime = Path(os.path.abspath(sys.argv[1]))
state_path = runtime / "state/release.json"
if runtime.is_symlink():
    raise SystemExit("knowledge runtime root cannot be a symlink")
runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
if state_path.is_symlink():
    raise SystemExit("knowledge release state cannot be a symlink")
lock_path = runtime / "writer.lock"
if lock_path.is_symlink():
    raise SystemExit("knowledge writer lock cannot be a symlink")
with open(lock_path, "a+b") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {
            "schema": "knowledge/1", "release": "uninitialized", "epoch": 1,
            "manifest_sha256": "0" * 64,
        }
    if not isinstance(state, dict):
        raise SystemExit("knowledge release state is invalid")
    state["phase"] = "blocked"
    temporary = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, state_path)
PY
}

backup_knowledge_runtime() {
  python3 - "$@" <<'PY'
import shutil
from pathlib import Path
import sys

runtime, backup = map(Path, sys.argv[1:3])
if runtime.is_symlink():
    raise SystemExit("knowledge backup refuses runtime-root symlink")
for relative in ("install.json", "state/release.json", "state/requirements.sha256", "bin/knowledge"):
    source = runtime / relative
    if source.is_symlink():
        raise SystemExit(f"knowledge backup refuses symlink: {relative}")
    if source.exists():
        if not source.is_file():
            raise SystemExit(f"knowledge backup expected file: {relative}")
        target = backup / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
PY
}

run_remote_deploy_function() {
  local function_name=$1 definition arguments
  shift
  definition=$(declare -f "$function_name"; declare -f hold_validator_source)
  printf -v arguments '%q ' "$@"
  rx "$definition"$'\n'"$function_name $arguments"
}

install_mac_skills() {
  python3 - "$@" <<'PY'
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys

source_root, target_root, lock_path = map(Path, sys.argv[1:4])


def hash_entry(path):
    if path.is_symlink():
        value = b"symlink\0" + os.readlink(path).encode("utf-8", "surrogateescape")
    elif path.is_file():
        value = b"file\0" + stat.S_IMODE(path.stat().st_mode).to_bytes(2, "big") + path.read_bytes()
    else:
        raise RuntimeError(f"unsupported skill entry: {path}")
    return hashlib.sha256(value).hexdigest()


def path_within(path, roots):
    return any(path == root or root in path.parents for root in roots)


def resolve_destination(path, approved_roots):
    seen = set()

    def follow(candidate):
        marker = os.path.abspath(candidate)
        if marker in seen:
            raise RuntimeError(f"skill destination symlink loop: {candidate}")
        link = Path(os.readlink(candidate))
        destination = link if link.is_absolute() else candidate.parent / link
        seen.add(marker)
        resolved = resolve(destination)
        seen.remove(marker)
        return resolved

    def resolve(current):
        current = Path(current)
        if not current.is_absolute():
            raise RuntimeError(f"skill destination is not absolute: {current}")
        parts = current.parts
        matching_roots = [
            root
            for root in approved_roots
            if parts[:len(root.parts)] == root.parts
        ]
        if not matching_roots:
            raise RuntimeError(f"skill destination leaves approved roots: {current}")
        root = max(matching_roots, key=lambda item: len(item.parts))
        resolved = follow(root) if root.is_symlink() else root
        for part in parts[len(root.parts):]:
            if part in ("", "."):
                continue
            if part == "..":
                resolved = resolved.parent
                if not path_within(resolved, approved_roots):
                    raise RuntimeError(f"skill destination leaves approved roots: {current}")
                continue
            candidate = resolved / part
            if candidate.is_symlink():
                resolved = follow(candidate)
            else:
                resolved = candidate
            if not path_within(resolved, approved_roots):
                raise RuntimeError(f"skill destination leaves approved roots: {resolved}")
        return resolved

    return resolve(path)


def snapshot(root, approved_roots=None):
    result = {}
    if not root.exists():
        return result

    def add_directory(directory, prefix, ancestors):
        directory = Path(directory).resolve(strict=True)
        if directory in ancestors:
            raise RuntimeError(f"skill destination directory loop: {directory}")
        if not directory.is_dir():
            raise RuntimeError(f"skill destination is not a directory: {directory}")
        ancestors.add(directory)
        for current, dirs, files in os.walk(directory, followlinks=False):
            base = Path(current)
            relative_base = prefix / base.relative_to(directory)
            for name in list(dirs):
                # interpreter and test caches are not skill content: a mirror that had been tested shipped its
                # .pyc files, and clearing them later read as live drift (2026-11-10)
                if name in ("__pycache__", ".pytest_cache"):
                    dirs.remove(name)
                    continue
                path = base / name
                relative = relative_base / name
                if path.is_symlink():
                    result[relative.as_posix()] = hash_entry(path)
                    dirs.remove(name)
                    if approved_roots is not None:
                        destination = resolve_destination(path, approved_roots)
                        if destination.exists():
                            if not destination.is_dir():
                                raise RuntimeError(
                                    f"skill directory symlink target is not a directory: {path}"
                                )
                            add_directory(destination, relative, ancestors)
            for name in files:
                path = base / name
                result[(relative_base / name).as_posix()] = hash_entry(path)
        ancestors.remove(directory)

    for skill in ("daily", "vault-cleanup"):
        top = root / skill
        if not top.exists() and not top.is_symlink():
            continue
        if top.is_symlink():
            result[skill] = hash_entry(top)
            if approved_roots is not None:
                destination = resolve_destination(top, approved_roots)
                if destination.exists():
                    if not destination.is_dir():
                        raise RuntimeError(
                            f"skill root symlink target is not a directory: {top}"
                        )
                    add_directory(destination, Path(skill), set())
            continue
        if not top.is_dir():
            raise RuntimeError(f"skill root is not a directory: {top}")
        add_directory(top, Path(skill), set())
    return result


def read_lock(path):
    if path.is_symlink():
        raise RuntimeError("skill deployment lock cannot be a symlink")
    if not path.exists():
        return None
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, relative = line.split("  ", 1)
        parts = Path(relative).parts
        if (
            len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
            or relative in values
            or not parts
            or parts[0] not in ("daily", "vault-cleanup")
            or any(part in (".", "..") for part in parts)
        ):
            raise RuntimeError("skill deployment lock is malformed")
        values[relative] = digest
    return values


try:
    source_root = source_root.resolve(strict=True)
    target_root = Path(os.path.abspath(target_root))
    if target_root.is_symlink():
        raise RuntimeError("skill destination root cannot be a symlink")
    source = snapshot(source_root)
    if not source or any(not (source_root / name).is_dir() or (source_root / name).is_symlink() for name in ("daily", "vault-cleanup")):
        raise RuntimeError("skill mirrors must contain daily and vault-cleanup")
    home_root = target_root.parent.parent
    aliases = (
        (home_root / ".gjc/agent/skills/daily", target_root / "daily"),
        (home_root / ".claude/skills/vault-cleanup", target_root / "vault-cleanup"),
    )
    for alias, expected in aliases:
        # an alias is a symlink itself or reached through a symlinked parent (~/.claude/skills -> ~/.gjc/skills);
        # either way it must resolve to exactly the approved root and is never written through
        if alias.resolve(strict=False) == alias.absolute():
            raise RuntimeError(f"skill alias does not resolve through a symlink: {alias}")
        if alias.resolve(strict=False) != expected.resolve(strict=False):
            raise RuntimeError(f"skill alias resolves outside its approved root: {alias}")
    target_root.mkdir(parents=True, exist_ok=True)
    target_root = target_root.resolve(strict=True)
    approved_roots = tuple(
        root / name
        for root in (source_root, target_root)
        for name in ("daily", "vault-cleanup")
    )
    old_lock = read_lock(lock_path)
    managed_targets = {target_root / relative for relative in source}
    resolved_targets = {}
    resolved_destinations = {}
    for relative in source:
        target = target_root / relative
        destination = resolve_destination(target, approved_roots)
        if destination != target:
            source_path = source_root / relative
            if destination.exists() and not destination.is_file():
                raise RuntimeError(f"skill symlink destination is not a file: {target}")
            if destination in managed_targets and destination != target:
                raise RuntimeError(f"skill symlink aliases another managed entry: {target}")
            if destination in resolved_targets and resolved_targets[destination] != relative:
                raise RuntimeError(f"skill symlinks share a resolved destination: {target}")
            if (
                path_within(destination, (source_root,))
                and destination != source_path.resolve(strict=True)
            ):
                raise RuntimeError(f"skill destination resolves into the read-only mirror: {target}")
            resolved_targets[destination] = relative
            resolved_destinations[relative] = destination
    live = snapshot(target_root, approved_roots)
    # only managed (previously installed) files are checked for drift; owner-only files in the skill
    # directories (plans, backups, audit results) are never compared, replaced or removed
    if old_lock is not None and {relative: live.get(relative) for relative in old_lock} != old_lock:
        raise RuntimeError("live skill drift from locks/deployed-mac-skills.sha256")
    for relative, expected in source.items():
        if old_lock is not None and relative in old_lock:
            continue
        source_path = source_root / relative
        target = target_root / relative
        if relative in resolved_destinations and not source_path.is_symlink():
            resolved = resolved_destinations[relative]
            if resolved.exists() and (
                not resolved.is_file() or hash_entry(resolved) != expected
            ):
                raise RuntimeError(f"untracked skill destination collision: {relative}")
        elif target.exists() and not target.is_symlink():
            if source_path.is_symlink() or not target.is_file() or hash_entry(target) != expected:
                raise RuntimeError(f"untracked skill destination collision: {relative}")

    if old_lock is not None:
        for relative in set(old_lock) - set(source):
            path = target_root / relative
            if (
                path not in resolved_targets
                and not path.is_symlink()
                and path.is_file()
            ):
                path.unlink()
    for relative in sorted(source):
        source_path = source_root / relative
        target = target_root / relative
        if relative in resolved_destinations:
            destination = resolved_destinations[relative]
            if resolve_destination(target, approved_roots) != destination:
                raise RuntimeError(f"skill destination symlink changed during install: {target}")
            if source_path.is_symlink():
                continue
            if destination == source_path.resolve(strict=True):
                continue
            if path_within(destination, (source_root,)):
                raise RuntimeError(f"skill destination resolves into the read-only mirror: {target}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
            shutil.copyfile(source_path, temporary)
            os.chmod(temporary, stat.S_IMODE(source_path.stat().st_mode))
            os.replace(temporary, destination)
            continue
        if target.is_symlink():
            raise RuntimeError(f"skill destination symlink appeared during install: {target}")
        current = target_root
        for part in Path(relative).parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise RuntimeError(f"skill destination crosses symlink: {current}")
            current.mkdir(exist_ok=True)
        if source_path.is_symlink():
            if target.exists():
                if target.is_dir() and any(target.iterdir()):
                    raise RuntimeError(f"cannot replace nonempty skill directory: {target}")
                shutil.rmtree(target) if target.is_dir() else target.unlink()
            os.symlink(os.readlink(source_path), target)
        else:
            if target.exists() and target.is_dir():
                if any(target.iterdir()):
                    raise RuntimeError(f"cannot replace nonempty skill directory: {target}")
                target.rmdir()
            temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
            shutil.copyfile(source_path, temporary)
            os.chmod(temporary, stat.S_IMODE(source_path.stat().st_mode))
            os.replace(temporary, target)

    installed = snapshot(target_root, approved_roots)
    for relative, expected in source.items():
        target = target_root / relative
        if relative in resolved_destinations:
            destination = resolved_destinations[relative]
            if resolve_destination(target, approved_roots) != destination:
                raise RuntimeError(f"skill destination symlink changed during install: {target}")
            source_path = source_root / relative
            if not source_path.is_symlink():
                if (
                    destination != source_path.resolve(strict=True)
                    and (not destination.is_file() or hash_entry(destination) != expected)
                ):
                    raise RuntimeError(f"installed skill hash mismatch: {relative}")
        elif target.is_symlink():
            source_path = source_root / relative
            if not source_path.is_symlink() or os.readlink(target) != os.readlink(source_path):
                raise RuntimeError(f"skill destination symlink appeared during install: {target}")
            resolve_destination(target, approved_roots)
        elif installed.get(relative) != expected:
            raise RuntimeError(f"installed skill hash mismatch: {relative}")
    if snapshot(source_root) != source:
        raise RuntimeError("skill mirror changed during install")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise RuntimeError("skill deployment lock cannot be a symlink")
    temporary = lock_path.with_name(f".{lock_path.name}.{os.getpid()}.tmp")
    # the lock records exactly the mirror-managed entries, as installed (owner-only files stay untracked)
    managed = {key: installed[key] for key in source if key in installed}
    temporary.write_text("".join(f"{managed[key]}  {key}\n" for key in sorted(managed)), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, lock_path)
    print("installed mac skill mirrors: daily, vault-cleanup")
except Exception as exc:
    print(f"mac skill install refused: {exc}", file=sys.stderr)
    sys.exit(1)
PY
}

verify_incoming_crosswalk() {
  python3 - "$@" <<'PY'
import hashlib, json, os, stat, sys
from pathlib import Path
root, expected_json, destination = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
expected = json.loads(expected_json)
if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) != 0o700:
    raise SystemExit("unsafe incoming crosswalk directory")
actual = {}
for path in root.rglob("*"):
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise SystemExit("incoming crosswalk entry is not owner-only")
    if stat.S_ISREG(info.st_mode):
        actual[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    elif not stat.S_ISDIR(info.st_mode):
        raise SystemExit("unsafe incoming crosswalk entry")
if actual != expected:
    raise SystemExit("incoming crosswalk bytes or file set differ")
if destination:
    target = Path(destination)
    if os.path.lexists(target):
        raise SystemExit("incoming crosswalk target appeared during transfer")
    os.rename(root, target)
    fd = os.open(target.parent, os.O_RDONLY); os.fsync(fd); os.close(fd)
PY
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

# A deploy may touch both OCI and the Mac runtime; take target locks in a single fixed order before any preflight
# or mutation. The Python launcher passes the locked descriptors to this shell for the entire deploy lifetime.
if [ -z "${DEPLOY_LOCK_FDS:-}" ]; then
  exec python3 - "$0" "$@" <<'PY'
import fcntl, os, stat, sys
from pathlib import Path

script = Path(sys.argv[1]).resolve()
target = sys.argv[2] if len(sys.argv) > 2 else ""
groups = {
    "oci": ("oci",), "site": ("oci", "mac"), "oci-knowledge": ("oci",),
    "oci-telegram-adapter": ("oci",), "oci-gajaeway": ("oci", "mac"),
    "mac-knowledge": ("mac",), "mac-skills": ("mac",), "mac-launchagents": ("mac",), "sb-builder": ("mac",),
}.get(target, ())
root = Path(os.environ["SEOYU_ROOT"])
directory = root / "var" / "deploy-locks"
for part in (root / "var", directory):
    if part.is_symlink():
        raise SystemExit("unsafe deploy lock directory")
    part.mkdir(mode=0o700, exist_ok=True)
descriptors = []
for group in groups:
    path = directory / (group + ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    high_fd = fcntl.fcntl(fd, fcntl.F_DUPFD, 10)
    os.close(fd)
    fd = high_fd
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise SystemExit("unsafe deploy lock")
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.set_inheritable(fd, True)
    descriptors.append(str(fd))
env = os.environ.copy()
env["DEPLOY_LOCK_FDS"] = ",".join(descriptors) or "none"
os.execve("/bin/bash", ["bash", str(script), *sys.argv[2:]], env)
PY
fi
python3 - "$0" "${1:-}" "$DEPLOY_LOCK_FDS" <<'PY'
import fcntl, os, stat, sys
from pathlib import Path

script, target, encoded = sys.argv[1:]
groups = {
    "oci": ("oci",), "site": ("oci", "mac"), "oci-knowledge": ("oci",),
    "oci-telegram-adapter": ("oci",), "oci-gajaeway": ("oci", "mac"),
    "mac-knowledge": ("mac",), "mac-skills": ("mac",), "mac-launchagents": ("mac",), "sb-builder": ("mac",),
}.get(target, ())
fds = [] if encoded == "none" else [int(item) for item in encoded.split(",")]
if len(fds) != len(groups) or len(set(fds)) != len(fds):
    raise SystemExit("invalid deploy lock descriptors")
directory = Path(os.environ["SEOYU_ROOT"]) / "var/deploy-locks"
for group, fd in zip(groups, fds):
    path = directory / (group + ".lock")
    actual, named = os.fstat(fd), path.lstat()
    if not stat.S_ISREG(actual.st_mode) or not stat.S_ISREG(named.st_mode) or (actual.st_dev, actual.st_ino) != (named.st_dev, named.st_ino):
        raise SystemExit("deploy lock descriptor mismatch")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
PY

. "$(dirname "$0")/lib.sh"
T=${1:-}; shift || true
MAC_RUNTIME="$SEOYU_ROOT/var/knowledge/runtime"
case "$T" in
  mac-knowledge|oci-gajaeway)
    [ "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$ROOT")" = "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$SEOYU_ROOT")" ] || { echo "ABORT: Mac knowledge operations require the canonical checkout" >&2; exit 2; } ;;
esac
if [ "${1:-}" = "--status" ]; then
  [ $# -eq 1 ] || { echo "ABORT: unexpected status arguments" >&2; exit 2; }
  case "$T" in
    mac-knowledge) knowledge_hold_status "$MAC_RUNTIME" ;;
    oci-knowledge|site) rx() { ox "$@"; }; run_remote_deploy_function knowledge_hold_status /home/ubuntu/quartz-site/.knowledge /workspace/opt/knowledge ;;
    *) echo "ABORT: status applies to mac-knowledge, oci-knowledge or site" >&2; exit 2 ;;
  esac
  exit $?
fi
if [ "${1:-}" = "--hold" ] || { [ "${1:-}" = "--reopen" ] && [ "$T" != oci ]; }; then
  ACTION=$1; shift
  [ $# -ge 1 ] || { echo "ABORT: release id required" >&2; exit 2; }
  RELEASE_ID=$1; shift
  ALLOW=""
  if [ "$ACTION" = --hold ]; then
    if [ "$T" = mac-knowledge ]; then
      [ "$#" = 2 ] && [ "$1" = --allow ] || { echo "ABORT: Mac hold requires --allow" >&2; exit 2; }
      ALLOW=$2; shift 2
    else
      [ "$#" = 4 ] && [ "$1" = --allow-writer ] && [ "$3" = --allow-site ] || { echo "ABORT: OCI hold requires --allow-writer and --allow-site" >&2; exit 2; }
      ALLOW="$4|$2"; shift 4
    fi
  fi
  [ $# -eq 0 ] || { echo "ABORT: unexpected release arguments" >&2; exit 2; }
  case "$T" in
    mac-knowledge) RUNTIMES=("$MAC_RUNTIME"); remote=0 ;;
    oci-knowledge|site) RUNTIMES=(/home/ubuntu/quartz-site/.knowledge /workspace/opt/knowledge); remote=1 ;;
    *) echo "ABORT: hold applies to mac-knowledge, oci-knowledge or site" >&2; exit 2 ;;
  esac
  if [ "$remote" = 1 ]; then
    rx() { ox "$@"; }
    if [ "$ACTION" = --hold ]; then
      run_remote_deploy_function hold_knowledge_runtime "$RELEASE_ID" "$ALLOW" "${RUNTIMES[@]}"
    else
      run_remote_deploy_function reopen_knowledge_runtime "$RELEASE_ID" "${RUNTIMES[@]}"
    fi
  elif [ "$ACTION" = --hold ]; then
    mac_launchagent_state hold "$RUNTIMES" "$RELEASE_ID" "$HOME" "$(id -u)"
    hold_knowledge_runtime "$RELEASE_ID" "$ALLOW" "${RUNTIMES[@]}"
  else
    mac_launchagent_state reopen "$RUNTIMES" "$RELEASE_ID" "$HOME" "$(id -u)"
    reopen_knowledge_runtime "$RELEASE_ID" "${RUNTIMES[@]}"
  fi
  exit $?
fi
KNOWLEDGE_RELEASE_ID=""
ANCHOR_ARGS=()
HAS_ANCHOR=0
while [ $# -gt 0 ]; do
  case "$1" in
    --release-id)
      [ $# -ge 2 ] && [ -z "$KNOWLEDGE_RELEASE_ID" ] || { echo "ABORT: invalid --release-id" >&2; exit 2; }
      KNOWLEDGE_RELEASE_ID=$2; shift 2
      [[ "$KNOWLEDGE_RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "ABORT: invalid release id" >&2; exit 2; } ;;
    --crosswalk-anchor)
      [ $# -ge 3 ] && [ "$HAS_ANCHOR" = 0 ] || { echo "ABORT: --crosswalk-anchor requires anchor and evidence" >&2; exit 2; }
      case "$T" in mac-knowledge|oci-knowledge|oci-gajaeway) ;; *) echo "ABORT: target does not install a crosswalk" >&2; exit 2 ;; esac
      [[ "$2" = /* && "$3" = /* ]] || { echo "ABORT: local anchor paths must be absolute" >&2; exit 2; }
      ANCHOR_ARGS=(--crosswalk-anchor "$2" "$3"); HAS_ANCHOR=1; shift 3 ;;
    *) break ;;
  esac
done
[ "$HAS_ANCHOR" = 0 ] || [ -n "$KNOWLEDGE_RELEASE_ID" ] || { echo "ABORT: crosswalk anchor requires --release-id" >&2; exit 2; }
INSTALL_HOLD_ARGS=()
if [ -n "$KNOWLEDGE_RELEASE_ID" ]; then INSTALL_HOLD_ARGS=(--hold-release "$KNOWLEDGE_RELEASE_ID"); fi
if [ "$HAS_ANCHOR" = 1 ]; then INSTALL_HOLD_ARGS+=("${ANCHOR_ARGS[@]}"); fi
case "$T" in
  oci|oci-gajaeway|oci-knowledge|oci-telegram-adapter)
    rx() { ox "$@"; }
    hold_status=$(run_remote_deploy_function knowledge_hold_status /home/ubuntu/quartz-site/.knowledge /workspace/opt/knowledge)
    [ "$hold_status" != site-only ] || { echo "ABORT: incomplete release hold pair" >&2; exit 2; }
    if [ "$hold_status" = paired ]; then
      case "$T" in
        oci-gajaeway|oci-knowledge) admission=installer-stage ;;
        *) echo "ABORT: deploy refused under knowledge hold" >&2; exit 2 ;;
      esac
      [ -n "$KNOWLEDGE_RELEASE_ID" ] || { echo "ABORT: --release-id required under hold" >&2; exit 2; }
      admission_hold=/workspace/opt/knowledge/release-hold.json
      rx "python3 -c 'import json,sys; h=json.load(open(sys.argv[1])); sys.exit(not (h.get(\"release_id\")==sys.argv[2] and sys.argv[3] in h.get(\"allow\", [])))' '$admission_hold' '$KNOWLEDGE_RELEASE_ID' '$admission'" || { echo "ABORT: release step not admitted" >&2; exit 2; }
    elif [ -n "$KNOWLEDGE_RELEASE_ID" ]; then
      echo "ABORT: release id requires paired hold" >&2; exit 2
    fi
    ;;
esac
case "$T" in
  mac-knowledge|mac-skills|mac-launchagents|sb-builder|oci-gajaeway)
    mac_hold_status=$(knowledge_hold_status "$MAC_RUNTIME")
    if [ "$mac_hold_status" = paired ]; then
      [ -n "$KNOWLEDGE_RELEASE_ID" ] || { echo "ABORT: --release-id required under Mac hold" >&2; exit 2; }
      python3 - "$MAC_RUNTIME/release-hold.json" "$KNOWLEDGE_RELEASE_ID" <<'PY' || { echo "ABORT: Mac release step not admitted" >&2; exit 2; }
import json, sys
with open(sys.argv[1]) as stream:
    hold = json.load(stream)
if hold.get("release_id") != sys.argv[2] or "installer-stage" not in hold.get("allow", []):
    raise SystemExit(1)
PY
    elif [ -n "$KNOWLEDGE_RELEASE_ID" ] && { [ "$T" = mac-knowledge ] || [ "$T" = oci-gajaeway ]; }; then
      echo "ABORT: release id requires a Mac hold" >&2; exit 2
    fi
    ;;
esac
if [ "$T" = mac-knowledge ]; then
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh mac-knowledge" >&2; exit 2; }
  MAC_VAULT="$HOME/Documents/Personal-Vault"
  [ -d "$MAC_VAULT" ] || { echo "ABORT: Mac vault is missing: $MAC_VAULT" >&2; exit 1; }
  install_knowledge_runtime "$ROOT" "$ROOT/oci-gajaeway/knowledge" "$MAC_RUNTIME" "$MAC_VAULT" ${INSTALL_HOLD_ARGS[@]+"${INSTALL_HOLD_ARGS[@]}"}
  exit $?
fi
if [ "$T" = oci-knowledge ]; then
  # OCI writer runtime (owner 2026-11-06, Grok Bot stopped): installs /workspace/opt/knowledge from the gajae-way
  # knowledge source (deployed first with ops/deploy.sh oci-gajaeway knowledge/...) over the writer vault clone.
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh oci-knowledge" >&2; exit 2; }
  WS=/workspace; TS=$(date +%Y%m%d-%H%M%S); rx() { ox "$@"; }
  ox 'test -d /workspace/Personal-Vault/.git && test -f /home/ubuntu/.gajaeway/workspace/knowledge/knowledge.py' \
    || { echo "ABORT: deploy oci-gajaeway knowledge/ and clone /workspace/Personal-Vault first" >&2; exit 1; }
  if [ "$HAS_ANCHOR" = 1 ]; then
    local_anchor=${ANCHOR_ARGS[1]}; local_evidence=${ANCHOR_ARGS[2]}
    incoming="/workspace/opt/knowledge-incoming/$KNOWLEDGE_RELEASE_ID"
    manifest=$(python3 - "$local_anchor" "$local_evidence" <<'PY'
import hashlib, json, sys
from pathlib import Path
anchor, evidence = map(Path, sys.argv[1:])
if anchor.is_symlink() or not anchor.is_file() or evidence.is_symlink() or not evidence.is_dir():
    raise SystemExit("unsafe crosswalk inputs")
files = {"anchor.json": hashlib.sha256(anchor.read_bytes()).hexdigest()}
for path in evidence.rglob("*"):
    if path.is_symlink() or not (path.is_file() or path.is_dir()):
        raise SystemExit("unsafe crosswalk evidence entry")
    if path.is_file():
        files["evidence/" + path.relative_to(evidence).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
print(json.dumps(files, sort_keys=True, separators=(",", ":")))
PY
)
    if rx "test -e '$incoming' || test -L '$incoming'"; then
      run_remote_deploy_function verify_incoming_crosswalk "$incoming" "$manifest" "" || { echo "ABORT: existing incoming crosswalk differs or is unsafe" >&2; exit 2; }
    else
      stage=$(rx "umask 077; test ! -L /workspace/opt/knowledge-incoming && mkdir -p /workspace/opt/knowledge-incoming && chmod 700 /workspace/opt/knowledge-incoming && mktemp -d /workspace/opt/knowledge-incoming/.transfer-XXXXXXXX")
      rx "umask 077; test ! -L '$stage' && test \$(stat -c %a '$stage') = 700 && mkdir -m 700 '$stage/evidence' && cat > '$stage/anchor.json'" < "$local_anchor"
      COPYFILE_DISABLE=1 tar cf - -C "$local_evidence" . | rx "umask 077; tar xf - --no-same-owner --no-same-permissions -C '$stage/evidence'"
      run_remote_deploy_function verify_incoming_crosswalk "$stage" "$manifest" "$incoming" || { echo "ABORT: crosswalk incoming verification failed" >&2; exit 2; }
    fi
    REMOTE_INSTALL_ARGS=(--hold-release "$KNOWLEDGE_RELEASE_ID" --crosswalk-anchor "$incoming/anchor.json" "$incoming/evidence")
  else
    REMOTE_INSTALL_ARGS=()
    if [ -n "$KNOWLEDGE_RELEASE_ID" ]; then REMOTE_INSTALL_ARGS=(--hold-release "$KNOWLEDGE_RELEASE_ID"); fi
  fi
  run_remote_deploy_function install_knowledge_runtime /workspace /home/ubuntu/.gajaeway/workspace/knowledge /workspace/opt/knowledge /workspace/Personal-Vault --spread-chat "$(jq -er '.spread_chat_id // error("missing profile key: spread_chat_id")' "$SEOYU_PROFILE")" ${REMOTE_INSTALL_ARGS[@]+"${REMOTE_INSTALL_ARGS[@]}"}
  exit $?
fi
if [ "$T" = sb-builder ]; then
  # SilverBullet blog publisher (docs/system/knowledge.md "SilverBullet site"): install the sender and exporter into a
  # checksum-bound directory and stage the launch agent bound to that manifest. Never loads it; activation and the
  # activation is a separate owner-approved operation.
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh sb-builder" >&2; exit 2; }
  [ "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$ROOT")" = "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$SEOYU_ROOT")" ] || { echo "ABORT: sb-builder requires the canonical checkout" >&2; exit 2; }
  [ "$mac_hold_status" = none ] || { echo "ABORT: sb-builder install refused under Mac hold" >&2; exit 2; }
  SB_INSTALLED="$ROOT/var/site/sb-installed"
  SB_PLIST="$SB_INSTALLED.plist"
  SB_DOC=docs/system/knowledge.md
  SB_DOC_SHA=$(shasum -a 256 "$SEOYU_PRIVATE/$SB_DOC" | cut -d' ' -f1)
  # docs gate: a changed installation needs a knowledge.md edit since the previous sb-builder install
  if [ -f "$SB_INSTALLED/DOC_SHA256" ] && [ "$(<"$SB_INSTALLED/DOC_SHA256")" = "$SB_DOC_SHA" ]; then
    for pair in mac/ops/sb-send.py:sb-send.py site/sb_export.py:site/sb_export.py site/sb/library-manifest.txt:site/sb/library-manifest.txt mac/ops/io.seoyu.sb-publish.plist:sb-publish.template.plist; do
      cmp -s "$ROOT/${pair%%:*}" "$SB_INSTALLED/${pair#*:}" || { echo "ABORT: docs not updated for changed sb-builder code ($SB_DOC)" >&2; exit 2; }
    done
  fi
  # Core runtime + isolated vault clone the sender exports from (var/site/runtime): clone once from the Mac vault's
  # origin, refuse a dirty or foreign clone, then install/upgrade the Core with the same installer as mac-knowledge.
  SB_PROJECT="$ROOT/var/site/runtime"; SB_VAULT="$SB_PROJECT/vault"
  SB_ORIGIN=$(git -C "$HOME/Documents/Personal-Vault" remote get-url origin)
  mkdir -p "$SB_PROJECT"
  if [ ! -e "$SB_VAULT" ]; then git clone -q -- "$SB_ORIGIN" "$SB_VAULT"
  elif [ -L "$SB_VAULT" ] || [ ! -d "$SB_VAULT/.git" ]; then echo "ABORT: unsafe site vault $SB_VAULT" >&2; exit 2
  elif [ "$(git -C "$SB_VAULT" remote get-url origin)" != "$SB_ORIGIN" ]; then echo "ABORT: site vault origin differs" >&2; exit 2
  fi
  [ -z "$(git -C "$SB_VAULT" status --porcelain --untracked-files=all)" ] || { echo "ABORT: site vault is dirty" >&2; exit 2; }
  SB_CODE="$SB_PROJECT/.knowledge/code"; mkdir -p "$SB_CODE/site"
  for f in knowledge.py requirements-knowledge.txt vault-pipeline/vault.py vault-pipeline/compile.py vault-pipeline/crosswalk.py research-index/index.py research-index/primary_sources.py research-index/search.py; do
    mkdir -p "$SB_CODE/$(dirname "$f")"; [ ! -L "$SB_CODE/$f" ] || { echo "ABORT: unsafe Core source $f" >&2; exit 2; }
    install -m 644 "$ROOT/oci-gajaeway/knowledge/$f" "$SB_CODE/$f"
  done
  for f in vault_export.py prep_content.py; do [ ! -L "$SB_CODE/site/$f" ] || exit 2; install -m 644 "$ROOT/site/$f" "$SB_CODE/site/$f"; done
  install_knowledge_runtime "$SB_PROJECT" "$SB_CODE" "$SB_PROJECT/.knowledge" "$SB_VAULT" || { echo "ABORT: site Core install failed" >&2; exit 2; }
  SB_DIGEST=$(bash "$ROOT/ops/sb-install.sh" "$ROOT" "$SB_INSTALLED" "$SB_PLIST") || { echo "ABORT: sb-builder install failed" >&2; exit 2; }
  printf '%s\n' "$SB_DOC_SHA" > "$SB_INSTALLED/DOC_SHA256"
  printf '%s\n' "$SB_DIGEST" > "$SEOYU_PRIVATE/locks/deployed-sb-builder.sha256"
  echo "staged sb-builder $SB_DIGEST; plist $SB_PLIST (not loaded)"
  exit 0
fi
if [ "$T" = oci-sb ]; then
  # Static Vault publisher and isolated nginx. Install never
  # touches the shared ingress. `ingress` points the shared 127.0.0.1:8088 `location /` at the blog nginx;
  # `ingress-inverse <quartz-gen>` points it back at that frozen Quartz generation. Both keep /health/ and /usage/.
  [ "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$ROOT")" = "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$SEOYU_ROOT")" ] || { echo "ABORT: oci-sb requires the canonical checkout" >&2; exit 2; }
  SB_LOCK="$SEOYU_PRIVATE/locks/deployed-oci-sb.sha256"; SB_DOC=docs/system/knowledge.md
  case "${1:-}" in
    install)
      [ $# -eq 1 ] || { echo "usage: ops/deploy.sh oci-sb install" >&2; exit 2; }
      FILES="ops/sb-publish.py site/sb_export.py site/sb-blog-nginx.conf site/sb/library-manifest.txt site/oci/sb-publish site/static_reader.py site/reader_ui.py site/oci/sb-boot.service site/oci/sb-blog-nginx.service site/oci/hooks/swap site/oci/hooks/close site/oci/hooks/reload site/oci/hooks/check site/oci/hooks/closed.conf"
      DOC_SHA=$(shasum -a 256 "$SEOYU_PRIVATE/$SB_DOC" | cut -d' ' -f1)
      NEW=$(cd "$ROOT" && shasum -a 256 $FILES)
      if [ -f "$SB_LOCK" ] && [ "$(grep -v "  $SB_DOC$" "$SB_LOCK")" != "$NEW" ] && grep -q "^$DOC_SHA  $SB_DOC$" "$SB_LOCK"; then
        echo "ABORT: docs not updated for changed oci-sb code ($SB_DOC)" >&2; exit 2
      fi
      (cd "$ROOT" && COPYFILE_DISABLE=1 tar --no-xattrs -cf - $FILES) | ox 'set -euo pipefail
        A=/home/ubuntu/sb-site/app; S=$A.stage-$$; rm -rf "$S"; mkdir -p "$S"; tar -xf - -C "$S"
        mkdir -p "$S/ops" "$S/hooks"; mv "$S/site/oci/hooks/"* "$S/hooks/"; mv "$S/site/oci/sb-publish" "$S/sb-publish"
        mkdir -p /home/ubuntu/sb-site/nginx; chmod 700 /home/ubuntu/sb-site
        (cd "$S/site" && /usr/bin/python3 -B -c "import markdown_it, yaml, reader_ui; print(reader_ui.error_page(503))" > "$S/hooks/503.html")
        rm -rf "$A.old"; [ ! -d "$A" ] || mv "$A" "$A.old"; mv "$S" "$A"'
      ox "set -euo pipefail
        A=/home/ubuntu/sb-site/app; U=/home/ubuntu/.config/systemd/user
        # The isolated origin runs entirely as an unprivileged user unit.
        mkdir -p /home/ubuntu/sb-site/nginx/tmp
        install -m 644 \$A/site/oci/sb-boot.service \$A/site/oci/sb-blog-nginx.service \$U/
        systemctl --user daemon-reload; systemctl --user enable -q sb-blog-nginx.service sb-boot.service
        systemctl --user is-active -q sb-blog-nginx || systemctl --user start sb-blog-nginx
        systemctl --user is-active -q sb-blog-nginx
        [ \"\$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8095/)\" = 503 ] || [ -L /home/ubuntu/sb-site/current ]
        cd \$A && sha256sum ops/sb-publish.py site/*.py site/sb-blog-nginx.conf hooks/* sb-publish | sha256sum | cut -c1-16"
      { echo "$NEW"; echo "$DOC_SHA  $SB_DOC"; } > "$SB_LOCK"
      echo "installed oci-sb (blog nginx 127.0.0.1:8095, static HTML); shared ingress unchanged"
      ;;
    ingress|ingress-inverse)
      if [ "$1" = ingress ]; then
        [ $# -eq 1 ] || { echo "usage: ops/deploy.sh oci-sb ingress" >&2; exit 2; }
        ROOT_LINE='  location / { proxy_pass http://127.0.0.1:8095; proxy_buffering off; proxy_next_upstream off; proxy_intercept_errors off; error_page 502 504 = @closed; }\n  location @closed { return 503; }'
        DOC_ROOT=/home/ubuntu/sb-site/nginx/empty
      else
        [ $# -eq 2 ] && [[ "$2" =~ ^[0-9a-f]{32}$ ]] || { echo "usage: ops/deploy.sh oci-sb ingress-inverse <quartz-generation-hex>" >&2; exit 2; }
        ox "G=/home/ubuntu/quartz-site/.public.gen/$2; [ -d \$G ] && [ ! -L \$G ] && [ -d \$G/static ] && [ ! -L \$G/static ] || exit 1; for f in index.html 404.html static/contentIndex.json; do [ -f \$G/\$f ] && [ ! -L \$G/\$f ] && [ -s \$G/\$f ] || exit 1; done" ||
          { echo "ABORT: frozen Quartz generation $2 missing or incomplete" >&2; exit 2; }
        # authorization + integrity: the generation must be the recorded frozen inverse and its tree hash must match
        AUTH=$(awk -v g="$2" '$1 == g {print $2}' "$ROOT/ops/sb-ingress-inverse.authorized")
        [ -n "$AUTH" ] || { echo "ABORT: $2 is not an authorized inverse (ops/sb-ingress-inverse.authorized)" >&2; exit 2; }
        # fail closed: any non-regular, non-directory entry or traversal/hash error aborts; layout (dirs) is hashed too
        TREE=$(ox "set -euo pipefail; cd /home/ubuntu/quartz-site/.public.gen/$2
          BAD=\$(find . ! -type f ! -type d -print -quit) || { echo 'scan failed' >&2; exit 1; }
          [ -z \"\$BAD\" ] || { echo 'unsupported entry' >&2; exit 1; }
          { find . -type d -print0 | sort -z | xargs -0 -r printf 'D %s\\n'; find . -type f -print0 | sort -z | xargs -0 -r sha256sum; } | sha256sum | cut -d' ' -f1") ||
          { echo "ABORT: frozen Quartz generation $2 could not be verified" >&2; exit 2; }
        [ "$TREE" = "$AUTH" ] || { echo "ABORT: frozen Quartz generation $2 tree hash mismatch" >&2; exit 2; }
        launchctl print "gui/$(id -u)/io.seoyu.sb-publish" >/dev/null 2>&1 &&
          { echo "ABORT: unload io.seoyu.sb-publish first (publisher stays paused on rollback)" >&2; exit 2; }
        ROOT_LINE='  location / { try_files $uri $uri.html $uri/ =404; }\n  error_page 404 /404.html;'
        DOC_ROOT=/home/ubuntu/quartz-site/.public.gen/$2
      fi
      ox "set -euo pipefail; [ \"$1\" = ingress-inverse ] || mkdir -p $DOC_ROOT
        C=/etc/nginx/sites-enabled/quartz; [ -f \$C ] && [ ! -L \$C ] || { echo 'ABORT: unexpected sites-enabled/quartz' >&2; exit 1; }; TS=\$(date +%Y%m%d-%H%M%S)
        B=/etc/nginx/sb-ingress-backups/quartz.bak-\$TS; sudo -n mkdir -p /etc/nginx/sb-ingress-backups; sudo -n cp -p \$C \$B
        printf '%b\n' 'server {\n  listen 127.0.0.1:8088;\n  root $DOC_ROOT;\n  index index.html;\n  gzip_comp_level 5;\n  gzip_types application/json text/css application/javascript image/svg+xml application/xml;\n  add_header Cache-Control \"no-cache\" always;\n  location = /usage { return 301 /usage/; }\n  location /usage/ { alias /home/ubuntu/quartz-site/usage/; }\n  location = /health { return 301 /health/; }\n  location /health/ { alias /home/ubuntu/quartz-site/health/; }\n$ROOT_LINE\n}' | sudo -n tee \$C.next >/dev/null
        sudo -n mv \$C.next \$C
        if ! sudo -n nginx -t -q; then sudo -n cp -p \$B \$C; echo 'ABORT: nginx -t failed, restored' >&2; exit 1; fi
        sudo -n systemctl reload nginx; echo backup \$B"
      echo "shared ingress: $1 ${2:-}"
      ;;
    retire-trigger-key)
      # G003: drop the forced-command key of the retired vault GitHub workflow (comment vault-gha-trigger). Exactly one
      # matching line must exist; a dated backup is kept and every other key line must be byte-identical afterwards.
      [ $# -eq 1 ] || { echo "usage: ops/deploy.sh oci-sb retire-trigger-key" >&2; exit 2; }
      ox 'set -euo pipefail; K=$HOME/.ssh/authorized_keys; TS=$(date +%Y%m%d-%H%M%S)
        RE="^command=\"/home/ubuntu/quartz-site/trigger\.sh\",no-port-forwarding,no-pty,no-agent-forwarding,no-X11-forwarding ssh-ed25519 [A-Za-z0-9+/=]+ vault-gha-trigger$"
        n=$(grep -cE "$RE" "$K" || true)
        if [ "$n" = 0 ]; then echo "already retired"; exit 0; fi
        [ "$n" = 1 ] || { echo "ABORT: $n matching keys" >&2; exit 1; }
        cp -p "$K" "$K.bak-$TS"
        grep -vE "$RE" "$K.bak-$TS" > "$K.new"
        [ "$(($(wc -l < "$K.bak-$TS") - 1))" = "$(wc -l < "$K.new")" ] || { rm "$K.new"; echo "ABORT: unexpected diff" >&2; exit 1; }
        chmod 600 "$K.new"; mv "$K.new" "$K"; echo "retired vault-gha-trigger, backup $K.bak-$TS"'
      ;;
    *) echo "usage: ops/deploy.sh oci-sb install|ingress|ingress-inverse <quartz-gen>|retire-trigger-key" >&2; exit 2 ;;
  esac
  exit 0
fi
if [ "$T" = mac-skills ]; then
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh mac-skills" >&2; exit 2; }
  install_mac_skills "$ROOT/mac/skills" "$HOME/.gjc/skills" "$SEOYU_PRIVATE/locks/deployed-mac-skills.sha256"
  exit $?
fi
if [ "$T" = mac-launchagents ]; then
  if [ "${1:-}" = --g003-retire ] || [ "${1:-}" = --g003-inverse ]; then
    [ "$mac_hold_status" = none ] || { echo "ABORT: launchagent rename refused under Mac hold" >&2; exit 2; }
    [ $# -eq 2 ] || { echo "usage: ops/deploy.sh mac-launchagents --g003-retire|--g003-inverse <journal>" >&2; exit 2; }
    action=forward; [ "$1" != --g003-inverse ] || action=inverse
    python3 "$ROOT/ops/migrations/g003_launchagents.py" "$action" --root "$ROOT" --home "$HOME" --runtime "$MAC_RUNTIME" --domain "gui/$(id -u)" --journal "$2"
    exit $?
  fi
  # Stage plists only. Do not change launchd's enable mask or bootstrap jobs during a release hold.
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh mac-launchagents" >&2; exit 2; }
  LA="$HOME/Library/LaunchAgents"; DOM="gui/$(id -u)"; MLOCK="$SEOYU_PRIVATE/locks/deployed-mac-launchagents.sha256"
  SRCS="mac/ops/io.seoyu.ops-status.plist mac/ops/io.seoyu.seoyu-backup.plist
    mac/ops/io.seoyu.ops-maintain.plist
    mac/inventory/io.seoyu.ops-inventory.plist mac/ai-work/io.seoyu.efforts-usage.plist
    mac/sessions-events/io.seoyu.efforts-sessions.plist mac/gjc-search/io.seoyu.ops-search.plist
    mac/youtube-collab/io.seoyu.sources-youtube.plist mac/daily/io.seoyu.daily.plist"
  # seoyu-daily is compiled so Login Items shows its name and Full Disk Access can be granted to it.
  /usr/bin/cc -O2 -o "$ROOT/mac/bin/seoyu-daily" "$ROOT/mac/bin/seoyu-daily.c" || { echo "ABORT: cannot build seoyu-daily" >&2; exit 1; }
  BAK="$ROOT/evidence/ops/launchagents-bak/$(date +%Y%m%d-%H%M%S)"; : > "$MLOCK.new"
  RENDER="$ROOT/evidence/ops/launchagents-render"; rm -rf "$RENDER"; mkdir -p "$RENDER"
  for s in $SRCS; do
    render_launchagent "$ROOT/$s" "$RENDER/$(basename "$s")" || { echo "ABORT: cannot render $s" >&2; exit 1; }
    plutil -lint -s "$RENDER/$(basename "$s")" || { echo "ABORT: invalid plist $s" >&2; exit 1; }
    [ "$(plutil -extract Label raw "$RENDER/$(basename "$s")").plist" = "$(basename "$s")" ] || { echo "ABORT: $s Label differs from its file name" >&2; exit 1; }
    for k in StandardOutPath StandardErrorPath; do mkdir -p "$(dirname "$(plutil -extract "$k" raw "$RENDER/$(basename "$s")")")"; done
  done
  for s in $SRCS; do
    L=$(basename "$s" .plist); DST="$LA/$L.plist"
    SRC="$RENDER/$L.plist"
    if [ -f "$DST" ] && cmp -s "$SRC" "$DST"; then
      echo "same    $L"
    else
      if [ -f "$DST" ]; then mkdir -p "$BAK"; cp -p "$DST" "$BAK/"; fi
      install -m 644 "$SRC" "$DST"
      echo "staged  $L"
    fi
    cmp -s "$SRC" "$DST" || { echo "ABORT: readback failed for $L" >&2; exit 1; }
    echo "$(shasum -a 256 "$DST" | cut -d' ' -f1)  $L.plist" >> "$MLOCK.new"
  done
  mv "$MLOCK.new" "$MLOCK"
  exit 0
fi
if [ "$T" = oci-telegram-adapter ]; then
  # Our gajaeway-telegram build (docs/system/gajaeway.md "Telegram adapter build") from the committed HEAD of the
  # gajae-way worktree: tests, docs gate on gajaeway.md, build, back up the live binary, install, restart, verify.
  [ $# -eq 0 ] || { echo "usage: ops/deploy.sh oci-telegram-adapter" >&2; exit 2; }
  SRC="$HOME/Mine/gajae-way/.worktrees/tg-callback"; BIN=/home/ubuntu/gajaeway/bin/gajaeway-telegram
  DOC=docs/system/gajaeway.md; BUN="$HOME/.bun/bin/bun"; ALOCK="$SEOYU_PRIVATE/locks/deployed-oci-telegram-adapter.sha256"
  [ -z "$(git -C "$SRC" status --porcelain)" ] || { echo "ABORT: $SRC has uncommitted changes" >&2; exit 1; }
  REV=$(git -C "$SRC" rev-parse HEAD)
  DOC_SHA=$(shasum -a 256 "$SEOYU_PRIVATE/$DOC" | cut -d' ' -f1)
  # docs gate against this target's own lock (oci-gajaeway records the same page in locks/documented.sha256)
  [ -f "$ALOCK" ] && [ "$(cut -d' ' -f3 "$ALOCK")" = "$DOC_SHA" ] &&
    { echo "ABORT: docs not updated (edit $DOC for the adapter change)" >&2; exit 2; }
  (cd "$SRC" && PATH="$(dirname "$BUN"):$PATH" "$BUN" test --timeout 30000 packages/adapter-telegram) >/dev/null 2>&1 || { echo "ABORT: adapter tests fail in $SRC" >&2; exit 1; }
  OUT="$ROOT/evidence/ops/telegram-adapter/$REV"; mkdir -p "$OUT"
  (cd "$SRC" && "$BUN" build --compile --target=bun-linux-arm64 packages/adapter-telegram/src/main.ts --outfile "$OUT/gajaeway-telegram") >/dev/null
  SHA=$(shasum -a 256 "$OUT/gajaeway-telegram" | cut -d' ' -f1)
  ox true || { echo "oci unreachable" >&2; exit 1; }
  TS=$(date +%Y%m%d-%H%M%S)
  ox "cat > $BIN.new" < "$OUT/gajaeway-telegram"
  [ "$(ox "sha256sum $BIN.new" | cut -d' ' -f1)" = "$SHA" ] || { echo "ABORT: upload hash mismatch" >&2; exit 1; }
  ox "chmod 755 $BIN.new && cp -p $BIN $BIN.bak-$TS && mv $BIN.new $BIN && systemctl --user restart gajaeway-adapter-telegram && sleep 5 && systemctl --user is-active gajaeway-adapter-telegram" ||
    { echo "ABORT: adapter not active; rollback: cp $BIN.bak-$TS $BIN and restart" >&2; exit 1; }
  echo "$SHA $REV $DOC_SHA" > "$ALOCK"
  echo "deployed gajaeway-telegram $REV ($SHA), backup $BIN.bak-$TS"
  echo "record $DOC and locks/deployed-oci-telegram-adapter.sha256 in $SEOYU_PRIVATE together."
  exit 0
fi
WS=/workspace
case "$T" in
  oci) rx() { ox "$@"; }; reach() { ox true; } ;;
  # gajae-way workspace (instructions, procedures, ops scripts); the gateway re-reads procedure files at every firing
  oci-gajaeway) rx() { ox "$@"; }; reach() { ox true; }; WS=/home/ubuntu/.gajaeway/workspace ;;
  *) echo "usage: ops/deploy.sh oci|oci-gajaeway [--force] [paths...], site --status|--hold|--reopen, mac-knowledge, mac-skills, mac-launchagents, sb-builder, oci-sb, oci-knowledge, or oci-telegram-adapter" >&2; exit 2 ;;
esac
FORCE=0; [ "${1:-}" = "--force" ] && { FORCE=1; shift; }
LOCK="$SEOYU_PRIVATE/locks/deployed-$T.sha256"
T_FILES="tg/story.js tg/collector.js tg/alert/alertd.js tg/alert/send.js tg/alert/ledger.js tg/alert/dispatch.sh tg/alert/watchdog.sh"
T_GUARDS="tg/alert/dispatch.sh tg/alert/watchdog.sh"
cd "$ROOT/$T"
if [ "$T" = oci ] && [ "${1:-}" = "--reopen" ]; then
  reach || { echo "oci unreachable" >&2; exit 1; }
  # the deployed trending closure must be exactly what the lock records; its manifest hash is the release identity
  MANIFEST=$(for f in $T_FILES; do grep "  $f\$" "$LOCK" || { echo "missing $f" >&2; exit 1; }; done)
  HOST=$(rx "cd $WS && sha256sum $T_FILES")
  [ "$HOST" = "$MANIFEST" ] || { echo "ABORT: host trending files differ from locks/deployed-oci.sha256" >&2; exit 2; }
  SHA=$(printf '%s\n' "$MANIFEST" | shasum -a 256 | cut -d' ' -f1)
  rx "$WS/tg/alert/dispatch.sh release reopen $SHA"; exit $?
fi
SELECTIVE=0
if [ $# -gt 0 ]; then SELECTIVE=1; FILES=$(printf '%s\n' "$@"); else FILES=$(find . -type f ! -name '*.pyc' | sed 's#^\./##' | sort); fi
# oci-gajaeway/: monitors.json is the reconciliation record of the gateway DB, tests and the systemd unit stay on the Mac
[ "$T" = oci-gajaeway ] && FILES=$(echo "$FILES" | grep -vE '^monitors\.json$|\.test\.mjs$|\.service$')
reach || { echo "$T unreachable, nothing deployed" >&2; exit 1; }

RETIRED_RUNTIME="hermes/port_monitors.py hermes/scripts/health-gate.sh ops/hermesjobs.py ops/memaudit.py ops/memcapture.py ops/memlink.py ops/xcheck.py ops/xtrend.py ops/xwatch.py x/grok_x.py"
RETIRE_FILES=""
if [ "$SELECTIVE" = 0 ]; then
  case "$T" in
    oci) RETIRE_FILES="tg/remote.js tg/export.js tg/price-command.js" ;;
    oci-gajaeway) RETIRE_FILES="ops/fleet.sh ops/price.py ops/x-alerts.md ops/slack-brief.md ops/mail.md
      ops/sessions.md ops/research.md ops/security.md ops/digest.md ops/reflect.md ops/stars.md
      ops/tg-unread.md ops/listing-research.md ops/inbox-triage.md
      $RETIRED_RUNTIME" ;;
  esac
elif [ "$T" = oci-gajaeway ]; then
  # Selective releases retire only explicitly named, allowlisted paths.
  for f in $RETIRED_RUNTIME; do
    if printf '%s\n' "$FILES" | grep -Fxq "$f"; then
      RETIRE_FILES="$RETIRE_FILES $f"
      FILES=$(printf '%s\n' "$FILES" | grep -Fxv "$f" || true)
    fi
  done
  [ -n "$FILES" ] || { echo "include a live file to verify alongside retirement" >&2; exit 2; }
fi
REMOTE_FILES=$FILES
[ -n "$RETIRE_FILES" ] && REMOTE_FILES="$FILES
$(printf '%s\n' $RETIRE_FILES)"
REMOTE=$(echo "$REMOTE_FILES" | rx "cd $WS && "'while read -r f; do if [ -L "$f" ]; then echo "SYMLINK  $f"; elif [ -f "$f" ]; then sha256sum "$f"; else echo "-  $f"; fi; done')
PLAN=$(LOCAL="$(echo "$FILES" | xargs shasum -a 256)" REMOTE="$REMOTE" RETIRE="$RETIRE_FILES" FORCE=$FORCE python3 - "$LOCK" <<'EOF'
import os, sys
parse = lambda s: {l.split(None, 1)[1].strip(): l.split(None, 1)[0] for l in s.splitlines() if l.strip()}
local, remote = parse(os.environ["LOCAL"]), parse(os.environ["REMOTE"])
lock = parse(open(sys.argv[1]).read()) if os.path.exists(sys.argv[1]) else {}
retire = os.environ["RETIRE"].split()
unsafe = [f for f in retire if remote.get(f) == "SYMLINK"]
if unsafe:
    print("UNSAFE " + " ".join(unsafe)); sys.exit(0)
drift = [f for f in local if remote.get(f, "-") not in ("-", local[f], lock.get(f, remote.get(f)))]
drift += [f for f in retire if remote.get(f, "-") != "-" and lock.get(f) != remote[f]]
if drift and os.environ["FORCE"] != "1":
    print("DRIFT " + " ".join(drift)); sys.exit(0)
print("CHANGED " + " ".join(f for f in local if remote.get(f) != local[f]))
EOF
)
case "$PLAN" in
  UNSAFE*) echo "ABORT: refusing to remove a symlinked retired OCI bridge path: ${PLAN#UNSAFE }" >&2; exit 2 ;;
  DRIFT*) echo "ABORT: changed on $T since the last deploy (pull it into $T/ first, or --force): ${PLAN#DRIFT }" >&2; exit 2 ;;
esac
CHANGED=${PLAN#CHANGED }; CHANGED=${CHANGED# }
MAC_KNOWLEDGE_INSTALL=0
if [ "$T" = oci-gajaeway ]; then
  for f in $CHANGED; do case "$f" in knowledge/*) MAC_KNOWLEDGE_INSTALL=1 ;; esac; done
fi
RETIRE_PRESENT=$(REMOTE="$REMOTE" RETIRE="$RETIRE_FILES" python3 - <<'EOF'
import os
parse = lambda s: {line.split(None, 1)[1].strip(): line.split(None, 1)[0] for line in s.splitlines() if line.strip()}
remote = parse(os.environ["REMOTE"])
for path in os.environ["RETIRE"].split():
    if remote.get(path, "-") != "-":
        print(path)
EOF
)
if [ "$T" = oci-gajaeway ] && [ -n "$RETIRE_PRESENT" ]; then
  # Never remove the old procedure paths while the gateway can still reference them.
  G003_TABLE=$(base64 < "$ROOT/ops/migrations/g003_monitor_names.json" | tr -d '\n')
  rx "python3 - '$G003_TABLE'" <<'PY'
import base64, json, subprocess, sys
entries = json.loads(base64.b64decode(sys.argv[1]))
response = subprocess.run(['/home/ubuntu/gajaeway/bin/gajaeway', '--socket', '/home/ubuntu/.gajaeway/gateway.sock',
                           'monitors', 'list', '--json'], check=True, text=True, capture_output=True)
monitors = json.loads(response.stdout)['monitors']
by_id = {monitor['monitorId']: monitor for monitor in monitors}
if len(by_id) != len(monitors):
    raise SystemExit('ABORT: duplicate gateway monitor UUID')
for entry in entries:
    if not entry.get('ready') or entry['vault_bound'] or entry['old'] == entry['new']:
        continue
    monitor = by_id.get(entry['id'])
    if not monitor or monitor.get('name') != entry['new']:
        raise SystemExit('ABORT: gateway monitor names are not fully migrated')
    for field, values in entry.get('fields', {}).items():
        if field == 'instruction':
            replacements = values if isinstance(values, list) else [values]
            instruction = monitor.get(field, '')
            if any(item['new'] not in instruction or item['old'] in instruction for item in replacements):
                raise SystemExit('ABORT: gateway instruction is not fully migrated')
        elif monitor.get(field) != values['new']:
            raise SystemExit('ABORT: gateway procedure list is not fully migrated')
old_paths = {path for entry in entries for path in entry.get('fields', {}).get('procedureFiles', {}).get('old', [])
             if path not in entry.get('fields', {}).get('procedureFiles', {}).get('new', [])}
old_paths.update(item['old'] for entry in entries for item in (
    entry.get('fields', {}).get('instruction') if isinstance(entry.get('fields', {}).get('instruction'), list)
    else [entry.get('fields', {}).get('instruction', {})]) if item.get('old', '').startswith('ops/') and item['old'].endswith('.md'))
for monitor in monitors:
    if any(path in monitor.get('instruction', '') or path in monitor.get('procedureFiles', []) for path in old_paths):
        raise SystemExit('ABORT: gateway still references an old procedure path')
print('G003 gateway procedure retirement preflight passed')
PY
fi
# Docs gate: every changed file must be covered by a docs/system page (its "Covers:" line), and that page must have
# been edited since its last deploy ($SEOYU_PRIVATE/locks/documented.sha256). Prints the pages to record after a successful deploy.
DOCS=$(python3 - "$ROOT" "$T" $CHANGED $RETIRE_PRESENT <<'EOF'
import glob, hashlib, os, sys
root, host, files = sys.argv[1], sys.argv[2], sys.argv[3:]
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
covers = {}
for page in sorted(glob.glob(os.path.join(os.environ["SEOYU_PRIVATE"], "docs/system/*.md"))):
    for line in open(page):
        if line.startswith("Covers:"):
            covers[os.path.relpath(page, os.environ["SEOYU_PRIVATE"])] = line.split()[1:]
lock_path = os.path.join(os.environ["SEOYU_PRIVATE"], "locks/documented.sha256")
lock = {}
if os.path.exists(lock_path):
    for l in open(lock_path):
        if l.strip(): h, f = l.split(None, 1); lock[f.strip()] = h
need, bad = set(), []
for f in files:
    p = f"{host}/{f}"
    pages = [d for d, paths in covers.items() if any(p == c or (c.endswith("/") and p.startswith(c)) for c in paths)]
    if len(pages) != 1:
        bad.append(f"{p}: covered by {pages or 'no docs/system page'}")
    need.update(pages)
for d in sorted(need):
    if lock.get(d) == sha(os.path.join(os.environ["SEOYU_PRIVATE"], d)):
        bad.append(f"{d}: not updated since its last deploy")
if bad:
    print("BAD " + "; ".join(bad)); sys.exit(0)
print(" ".join(sorted(need)))
EOF
)
case "$DOCS" in
  BAD*) echo "ABORT: docs not updated (edit the docs/system page for the changed code): ${DOCS#BAD }" >&2; exit 2 ;;
esac
TREL=0
if [ "$T" = oci ]; then for f in $CHANGED; do case " $T_FILES " in *" $f "*) TREL=1 ;; esac; done; fi
if [ "$TREL" = 1 ] && [ "$SELECTIVE" = 1 ]; then
  echo "ABORT: trending files ($T_FILES) deploy only together, as a full ops/deploy.sh oci" >&2; exit 2
fi
if [ -n "$CHANGED" ]; then
  TS=$(date +%Y%m%d-%H%M%S)
  echo "$CHANGED" | tr ' ' '\n' | rx "cd $WS && while read -r f; do [ -f \"\$f\" ] && mkdir -p \"_deploy-bak/$TS/\$(dirname \"\$f\")\" && cp -p \"\$f\" \"_deploy-bak/$TS/\$f\"; done; true"
  if [ "$TREL" = 1 ]; then
    STAGE="_deploy-stage/$TS"
    # shellcheck disable=SC2086
    COPYFILE_DISABLE=1 tar czf - --no-xattrs $CHANGED | rx "mkdir -p $WS/$STAGE && cd $WS/$STAGE && tar xzf - --no-same-owner"
    STAGED=$(echo "$CHANGED" | tr ' ' '\n' | rx "cd $WS/$STAGE && "'while read -r f; do sha256sum "$f"; done')
    for f in $CHANGED; do
      want=$(shasum -a 256 "$f" | cut -d' ' -f1)
      echo "$STAGED" | grep -q "^$want  $f\$" || { echo "STAGE VERIFY FAILED: $f (nothing live changed)" >&2; exit 3; }
    done
    SCHECK=""; for f in $CHANGED; do case "$f" in *.js) SCHECK+="node --check '$f' || exit 1; " ;; *.sh) SCHECK+="bash -n '$f' || exit 1; " ;; esac; done
    rx "cd $WS/$STAGE && $SCHECK true" || { echo "STAGE SYNTAX FAILED (nothing live changed)" >&2; exit 3; }
    mv_live() { rx "cd $WS && for f in $*; do mkdir -p \"\$(dirname \"\$f\")\" && mv -f \"$STAGE/\$f\" \"\$f\"; done"; }
    GUARDS=""; REST=""
    for f in $CHANGED; do case " $T_GUARDS " in *" $f "*) GUARDS+=" $f" ;; *) REST+=" $f" ;; esac; done
    if rx "test -x $WS/tg/alert/dispatch.sh"; then
      # upgrade: the INSTALLED guard takes this run's hold before any byte changes; guards and core then move in
      # together, exclusively, after the drain
      rx "$WS/tg/alert/dispatch.sh release hold $TS" || { echo "HOLD FAILED (another run holds it): nothing changed" >&2; exit 4; }
      rx "$WS/tg/alert/dispatch.sh release drain $TS 300" || { echo "HELD (run $TS): drain did not finish; files stay staged in $WS/$STAGE" >&2; exit 4; }
      # shellcheck disable=SC2086
      rx "$WS/tg/alert/dispatch.sh release install $TS $WS/$STAGE $CHANGED" || { echo "HELD (run $TS): install refused; files stay staged in $WS/$STAGE" >&2; exit 4; }
    else
      # bootstrap: no guard on the host yet. The new guard admits nothing until a reopen (no release state), so it
      # goes first, then the hold, then the other guards; pre-guard senders are drained before the core moves in.
      mv_live tg/alert/dispatch.sh
      rx "$WS/tg/alert/dispatch.sh release hold $TS" || { echo "HOLD FAILED: guard installed, core untouched" >&2; exit 4; }
      GUARDS_REST=$(echo "$GUARDS" | tr ' ' '\n' | grep -v '^tg/alert/dispatch.sh$' | tr '\n' ' ')
      [ -n "${GUARDS_REST// /}" ] && mv_live $GUARDS_REST
      rx "$WS/tg/alert/dispatch.sh release drain $TS 300" || { echo "HELD (run $TS): drain did not finish; core files stay staged in $WS/$STAGE" >&2; exit 4; }
      # shellcheck disable=SC2086
      [ -n "${REST// /}" ] && { rx "$WS/tg/alert/dispatch.sh release install $TS $WS/$STAGE $REST" || { echo "HELD (run $TS): install refused; files stay staged in $WS/$STAGE" >&2; exit 4; }; }
    fi
  else
  # shellcheck disable=SC2086
  COPYFILE_DISABLE=1 tar czf - --no-xattrs $CHANGED | rx "cd $WS && "'tar xzf - --no-same-owner'
  fi
  AFTER=$(echo "$CHANGED" | tr ' ' '\n' | rx "cd $WS && "'while read -r f; do sha256sum "$f"; done')
  for f in $CHANGED; do
    want=$(shasum -a 256 "$f" | cut -d' ' -f1)
    echo "$AFTER" | grep -q "^$want  $f\$" || { echo "VERIFY FAILED: $f (backup in $WS/_deploy-bak/$TS)" >&2; exit 3; }
  done
  CHECK=""
  for f in $CHANGED; do case "$f" in
    *.js) CHECK+="node --check '$f' || exit 1; " ;;
    *.py) CHECK+="python3 -m py_compile '$f' || exit 1; " ;;
    *.sh) CHECK+="bash -n '$f' || exit 1; " ;;
  esac; done
  [ -n "$CHECK" ] && rx "cd $WS && $CHECK true"
  RESTART=""
  for f in $CHANGED; do case "$f" in
    tg/collector.js|tg/triage.js|tg/lib.js|tg/gram/common.js|tg/alert/ledger.js) RESTART+=" collector" ;;   # collector.js requires ledger.js (research intake)
  esac; case "$f" in
    tg/alert/alertd.js|tg/story.js|tg/lib.js) [ "$TREL" = 1 ] || RESTART+=" alertd" ;;   # a held release starts it on --reopen
  esac; done
  for f in $CHANGED; do case "$f" in */package-lock.json)
    rx "cd $WS/${f%/package-lock.json} && npm ci --omit=dev --omit=optional --no-audit --no-fund >/dev/null" && echo "npm ci done: ${f%/*}" ;;
  esac; done
  # stop and start in separate calls: collector.js refuses to start while any command line mentions it (incl. this ssh)
  if [[ "$RESTART" == *collector* ]]; then rx 'pkill -f "^node /workspace/tg/collector.js"; sleep 2; true'; rx 'setsid /workspace/tg/watchdog.sh </dev/null >/dev/null 2>&1; true'; echo "restarted collector"; fi
  if [[ "$RESTART" == *alertd* ]]; then rx 'pkill -f "^node /workspace/tg/alert/alertd.js"; sleep 2; true'; rx 'setsid /workspace/tg/alert/watchdog.sh </dev/null >/dev/null 2>&1; true'; echo "restarted alertd"; fi
  if [ "$T" != site ]; then
    python3 - "$LOCK" $CHANGED <<'EOF'
import hashlib, os, sys
lock_path, files = sys.argv[1], sys.argv[2:]
lock = {}
if os.path.exists(lock_path):
    for l in open(lock_path):
        if l.strip(): h, f = l.split(None, 1); lock[f.strip()] = h
for f in files: lock[f] = hashlib.sha256(open(f, "rb").read()).hexdigest()
open(lock_path, "w").write("".join(f"{lock[f]}  {f}\n" for f in sorted(lock)))
EOF
  fi
  if [ "$TREL" = 1 ]; then
    rx "$WS/tg/alert/dispatch.sh release migrate $TS" || { echo "HELD (run $TS): tg.db migration/inventory blocked; files are deployed and recorded; fix, then rerun: dispatch.sh release migrate $TS" >&2; exit 4; }
  fi
  echo "deployed: $CHANGED (backup $WS/_deploy-bak/$TS)"
  [ "$TREL" = 1 ] && echo "trending release HELD: run ops/deploy.sh oci --reopen"
else
  echo "code: $T already matches $T/"
fi
if [ "$T" = oci ]; then
  # every OCI deploy (also a retry with no file changes) ensures the knowledge dispatch gate exists; a missing gate
  # fails closed, and init never reopens an existing gate
  rx "cd $WS/tg && node alert/ledger.js knowledge-gate init" >/dev/null || { echo "ABORT: knowledge dispatch gate init failed" >&2; exit 2; }
fi
if [ $# -eq 0 ] && [ -f "$SEOYU_PRIVATE/crontab/$T" ]; then
  LIVE_CRON=$(rx 'crontab -l 2>/dev/null')
  # a line added on the host only is never dropped silently (2026-11-16: listing-feed.py was, and its feed went stale)
  HOST_ONLY=$(comm -23 <(printf '%s\n' "$LIVE_CRON" | grep -v '^[[:space:]]*$' | sort -u) <(sort -u "$SEOYU_PRIVATE/crontab/$T"))
  if [ -n "$HOST_ONLY" ]; then echo "CRONTAB DRIFT: lines on the host missing from $SEOYU_PRIVATE/crontab/$T (add them there, then redeploy):" >&2; printf '  %s\n' "$HOST_ONLY" >&2; exit 5; fi
  if [ "$LIVE_CRON" != "$(cat "$SEOYU_PRIVATE/crontab/$T")" ]; then rx 'crontab -' < "$SEOYU_PRIVATE/crontab/$T"; echo "crontab updated from $SEOYU_PRIVATE/crontab/$T"; else echo "crontab: matches"; fi
fi
if [ -n "$RETIRE_FILES" ]; then
  [ -n "${TS:-}" ] || TS=$(date +%Y%m%d-%H%M%S)
  if [ -n "$RETIRE_PRESENT" ]; then
    echo "$RETIRE_PRESENT" | rx "cd $WS && while read -r f; do if [ -L \"\$f\" ]; then echo \"ABORT: retired path became a symlink: \$f\" >&2; exit 2; fi; if [ -f \"\$f\" ]; then mkdir -p \"_deploy-bak/$TS/\$(dirname \"\$f\")\" && cp -p \"\$f\" \"_deploy-bak/$TS/\$f\" || exit 1; fi; done"
    for f in $RETIRE_PRESENT; do
      want=$(printf '%s\n' "$REMOTE" | grep "  $f\$" | awk '{print $1}')
      backup=$(rx "cd $WS && sha256sum '_deploy-bak/$TS/$f'")
      echo "$backup" | grep -q "^$want  _deploy-bak/$TS/$f\$" || { echo "ABORT: retired path backup verify failed: $f" >&2; exit 3; }
    done
    rx "cd $WS && for f in $(echo $RETIRE_PRESENT); do rm -f -- \"\$f\"; done"
  fi
  rx "cd $WS && for f in $(echo $RETIRE_FILES); do [ ! -e \"\$f\" ] && [ ! -L \"\$f\" ] || { echo \"ABORT: retired bridge file remains: \$f\" >&2; exit 1; }; done"
  python3 - "$LOCK" $RETIRE_FILES <<'EOF'
import os, sys
path, retired = sys.argv[1], set(sys.argv[2:])
lock = {}
if os.path.exists(path):
    for line in open(path):
        if line.strip(): digest, file = line.split(None, 1); lock[file.strip()] = digest
for file in retired:
    lock.pop(file, None)
open(path, "w").write("".join(f"{lock[file]}  {file}\n" for file in sorted(lock)))
EOF
  if [ -n "$RETIRE_PRESENT" ]; then echo "retired legacy files on $T: $RETIRE_PRESENT (backup $WS/_deploy-bak/$TS)"; fi
fi
if [ -n "$DOCS" ]; then
  python3 - "$ROOT" $DOCS <<'EOF'
import hashlib, os, sys
root, pages = sys.argv[1], sys.argv[2:]
path = os.path.join(os.environ["SEOYU_PRIVATE"], "locks/documented.sha256")
lock = {}
if os.path.exists(path):
    for line in open(path):
        if line.strip(): digest, page = line.split(None, 1); lock[page.strip()] = digest
for page in pages: lock[page] = hashlib.sha256(open(os.path.join(os.environ["SEOYU_PRIVATE"], page), "rb").read()).hexdigest()
open(path, "w").write("".join(f"{lock[page]}  {page}\n" for page in sorted(lock)))
EOF
fi
if [ "$MAC_KNOWLEDGE_INSTALL" = 1 ]; then
  MAC_VAULT="$HOME/Documents/Personal-Vault"
  [ -d "$MAC_VAULT" ] || { echo "ABORT: Mac vault is missing: $MAC_VAULT" >&2; exit 1; }
  install_knowledge_runtime "$ROOT" "$ROOT/oci-gajaeway/knowledge" "$MAC_RUNTIME" "$MAC_VAULT" ${INSTALL_HOLD_ARGS[@]+"${INSTALL_HOLD_ARGS[@]}"}
fi
echo "commit $T/; keep docs/system pages and locks in $SEOYU_PRIVATE in step."
