import base64
import contextlib
import copy
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import types

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


core = load("ace_test_core", ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py")
generator = load("ace_test_generator", ROOT / "oci-gajaeway/knowledge/vault-pipeline/gen_paths.py")
site = load("ace_test_site", ROOT / "site/vault_export.py")
compiler = load("ace_test_compiler", ROOT / "oci-gajaeway/knowledge/vault-pipeline/compile.py")
crosswalk = load("ace_test_crosswalk", ROOT / "oci-gajaeway/knowledge/vault-pipeline/crosswalk.py")
launcher = load("ace_test_launcher", ROOT / "oci-gajaeway/knowledge/knowledge.py")
index = load("ace_test_index", ROOT / "oci-gajaeway/knowledge/research-index/index.py")

# Public octocat/Hello-World commit 7fd1a60, one README, packaged as refs/crosswalk/old.
SYNTHETIC_BASE_BUNDLE = (
    "IyB2MiBnaXQgYnVuZGxlCjdmZDFhNjBiMDFmOTFiMzE0ZjU5OTU1YTRlNGQ0ZTgwZDhlZGYxMWQgcmVmcy9jcm9zc3dhbGsvb2xkCgpQQUNLAAAAAgAAAAedFHicnY1LasMwFEXnXsWDjpM+/S0IpRtoO2g3oM9VbLAtV1HI9mso3UBnl8M9nN4AihpIoQQfIYtktgkiOvbZjsZFdmx91JbHYQ8NWydjVJLsXGHkpLLJyWThpJXFhqD9CHuoZcTf31nptVBiBISF8TnEGFIUUbP2R1rKwlmxGsK9T7XR1wT6SL2m0OlSf8frVh8TGs6pri8klBLsjBRMJx6Zh4Ouc+/4lzy8oV1B+31ZqOH7jlunJ0ul1ZU+95BwneqtP++hp+kkhuEdD1rmDXQksGWqhcq84PwDVGZmf5MTeJytjjtuxCAQhnufYi5ga8AGjBStUm+RInuCAQYbBcPKSxTt7UOUIhdI+/3PdjKDW5g9RbKOZZSI2rNwBm3QqzIODWrrFo3rcKeTSwOlZi/RmIgc/BxU8CoII7WMmmixK+sejSsP9Nn2esK17qXwM/epK/kPeK85p/KAlz9hOn/Z63ZQypOvxwXELJQ1atYCxn4Ch06P1Br/X+Pwxl/QXQzUgEuAGiGmzBOM4y1thX9IBPeE2508b3t9tG8HRmIelQt4nJ2MwQkDIRAA/1ZhAwkq6iqEkFZc3c35MILZ6z8HdxXkOQMzsog0V/YlI5aYAnjnMtgWwXoIFggDNW7IPjVVdtnm0rUMWvMzKvFRPy58vbtsO97rHE9tXY4mJohJ30wyRh12dBH6r1bc11f0OVE/hDo5Z6ICeJwzNDAwMzFRCHJ1dPF1ZZjBxRsvuczb22BFrRPbqnsRRdkJjwGaOAr+PXic80jNyclXCM8vyklR5AIAIJEESKICeJwzNDAwMzFRCHJ1dPF1ZTha9z/09YGjnsUTrL5+115TVKbz5QsA1aQPSjx4nPNIzcnJVwjPL8pJUQQAHEkEPvzBXiuHXcpawQJjIQa0af3b8ZKT"
)


def note():
    blocks = "".join(f"<!-- daily:{name}:start -->\n{name}\n<!-- daily:{name}:end -->\n" for name in ("focus", "efforts", "atlas", "operations", "next"))
    return "---\ntype: daily\ntitle: Day\ndate: 2026-12-05\naliases: []\ntags: []\ndaily_schema: 3\nstats: {}\nstat_coverage: {}\n---\nTODO: keep\n" + blocks


def test_generated_paths_match_and_are_immutable():
    generated = ROOT / "mac/skills/daily/ace_paths.py"
    assert generated.read_text(encoding="utf-8") == generator.generated()
    paths = load("ace_test_generated", generated)
    assert dict(paths.ACE_PATHS) == dict(core.ACE_PATHS)
    assert paths.ACE_CONTRACT_SHA256 == core.ACE_CONTRACT_SHA256
    for path, content in generator.outputs().items():
        assert path.read_text(encoding="utf-8") == content
    with pytest.raises(TypeError):
        core.ACE_PATHS["daily"] = "other"


@pytest.mark.parametrize("path,role", [
    ("Atlas/Notes/test.md", "notes"), ("Atlas/Sources/ai/a.md", "sources"),
    ("Atlas/Maps/Home.md", "maps"), ("Calendar/Daily/26-12/261205.md", "daily"),
    ("Calendar/Weekly/a.md", "weekly"), ("Efforts/On/a/_index.md", "efforts"),
    ("Inbox/a.md", "inbox"), ("Calendar/Logs/261205.md", "logs"),
    ("Efforts/On/a/records/a.md", None), ("Atlas/Notes/.git/x.md", None),
])
def test_roles_and_denials(path, role):
    assert core.ace_role(path) == role
    if role == "logs":
        assert not core.eligibility(path)[0]


def test_site_map_allowlist_and_home_export(tmp_path):
    with pytest.raises(RuntimeError, match="contracts differ"):
        site._read_vault(SimpleNamespace(ACE_CONTRACT_SHA256="0" * 64), tmp_path)
    assert site._is_moc_path_allowed(core, "Atlas/Maps/Home.md")
    assert site._is_moc_path_allowed(core, "Atlas/Maps/AI.md")
    assert not site._is_moc_path_allowed(core, "Atlas/Maps/unlisted.md")
    assert not site._is_moc_path_allowed(core, "Atlas/Maps/sub/AI.md")
    assert site._is_moc_path_allowed(core, "Atlas/Notes/example.md")
    site._write_note(core, tmp_path, core.ACE_PATHS["home"], {"type": "index"}, {"sections": [{"text": "# Home\n"}]}, {})
    assert (tmp_path / "index.md").read_text(encoding="utf-8").endswith("# Home\n")
    assert not (tmp_path / core.ACE_PATHS["home"]).exists()


def test_site_export_publishes_home_and_refuses_private_logs(tmp_path):
    vault = tmp_path / "vault"
    def write(path, text):
        target = vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    write("Atlas/Maps/Home.md", "---\ntype: index\ntitle: Home\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Home\n")
    write("Atlas/Maps/AI.md", "---\ntype: moc\ntitle: AI\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# AI\n")
    write("Atlas/Maps/Hidden.md", "---\ntype: moc\ntitle: Hidden\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Hidden\n")
    write("Calendar/Logs/261205.md", "<!-- daily:log:261205 -->\nPRIVATE_DETAIL\n")
    output = tmp_path / "output"
    site.export(vault, ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py", output)
    assert (output / "index.md").is_file()
    assert (output / "Atlas/Maps/AI.md").is_file()
    assert not (output / "Atlas/Maps/Hidden.md").exists()
    assert not (output / "Calendar/Logs/261205.md").exists()


def test_daily_create_patch_and_authored_protection():
    path = "Calendar/Daily/26-12/261205.md"
    text = note()
    assert core._validate_daily(path, None, text, "create") == ["daily:init"]
    changed = text.replace("\nfocus\n", "\nupdated\n")
    assert core._validate_daily(path, text, changed, "patch") == ["daily:section:focus:1"]
    with pytest.raises(core.KnowledgeError):
        core._validate_daily(path, text, changed.replace("TODO: keep", "TODO: lost"), "patch")
    with pytest.raises(core.KnowledgeError):
        core._validate_daily(path, None, text.replace("daily_schema: 3", "daily_schema: 2"), "create")
    with pytest.raises(core.KnowledgeError):
        core._validate_daily(path, None, text.replace("daily:atlas:end", "daily:focus:end"), "create")
    with pytest.raises(core.KnowledgeError):
        core._validate_daily("Calendar/Daily/26-11/261205.md", None, text, "create")


def test_daily_schema_two_never_transitions_without_cutover_authority():
    path = "Calendar/Daily/26-12/261205.md"
    with pytest.raises(core.KnowledgeError, match="authorized cutover migration"):
        core._validate_daily(path, note().replace("daily_schema: 3", "daily_schema: 2"), note(), "patch")


def test_daily_cutover_authorization_binds_date_path_and_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    root = str(tmp_path.resolve())
    vault = tmp_path / "vault"
    vault.mkdir()
    path = "Calendar/Daily/26-12/261205.md"
    before = "---\ntype: daily\ntitle: Day\ndate: 2026-12-05\naliases: []\ntags: []\ndaily_schema: 2\nstats: {github: null, slack: null, sessions: null}\n---\nTODO: keep\n"
    target = vault / path
    target.parent.mkdir(parents=True)
    target.write_text(before, encoding="utf-8")
    imports = vault / ".gjc/evidence/daily-import"
    imports.mkdir(parents=True)
    ledger = {"schema": "daily-import-ledger/1", "target_root": str(vault),
              "target_commit": "55c4db6bc53d0a01edeacd3373b64456403025c9", "cutover_date": "261205",
              "cutover_partial": {"date": "2026-12-05", "path": path, "sha256": core.hash_bytes(before.encode())}}
    ledger_path = imports / "ledger.json"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    ledger_path.chmod(0o600)
    monkeypatch.setattr(core, "_git_head", lambda root: ledger["target_commit"])
    monkeypatch.setattr(core, "_daily_target_commit", lambda lease: ledger["target_commit"])
    monkeypatch.setattr(core, "_daily_import_blob_hash", lambda *args: core.hash_bytes(before.encode()))
    lease = SimpleNamespace(vault=str(vault), project_root=root, writer="migration", maintenance=True)
    receipt = core.issue_daily_cutover_authorization(ledger_path, lease)
    assert receipt["cutover_partial"] == ledger["cutover_partial"]
    assert core._daily_cutover_authorized(str(vault), path, before, lease)
    assert not core._daily_cutover_authorized(str(vault), path, before + "changed", lease)
    assert not core._daily_cutover_authorized(str(vault), "Calendar/Daily/26-12/261204.md", before, lease)
    completed = before.replace("github: null", "github: 1")
    target.write_text(completed, encoding="utf-8")
    ledger["cutover_partial"]["sha256"] = core.hash_bytes(completed.encode())
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(core, "_daily_import_blob_hash", lambda *args: core.hash_bytes(completed.encode()))
    with pytest.raises(core.KnowledgeError, match="not an uncollected partial"):
        core.issue_daily_cutover_authorization(ledger_path, lease)
    assert not core.is_partial_current_note(before + "<!-- daily:focus:start -->", "261205")
    assert not core.is_partial_current_note(before, "261204")
    assert not core.is_partial_current_note(before.replace("sessions: null", "sessions: {}"), "261205")
    ledger["cutover_partial"]["date"] = "2026-12-04"
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="partial binding invalid"):
        core.issue_daily_cutover_authorization(ledger_path, lease)


def test_launcher_refuses_writers_after_loading_checked_core(tmp_path, monkeypatch, capsys):
    (tmp_path / "release-hold.json").write_text('{}', encoding="utf-8")
    monkeypatch.setattr(launcher, "_load_checked_modules", lambda *args, **kwargs: (str(tmp_path), {"core": core}))
    assert launcher.main(["pull"], runtime=str(tmp_path)) == 2
    assert "release_held" in capsys.readouterr().err


def test_crosswalk_held_commands_require_matching_release_and_allowance(tmp_path):
    hold = tmp_path / "release-hold.json"
    with pytest.raises(launcher._LauncherFailure, match="release_hold_required"):
        launcher._check_release_hold(str(tmp_path), core, crosswalk_release="release-1")
    value = {"schema": "knowledge-release-hold/1", "release_id": "release-1",
             "held_at": "2026-12-05T00:00:00Z", "allow": []}
    hold.write_text(json.dumps(value), encoding="utf-8")
    hold.chmod(0o400)
    with pytest.raises(launcher._LauncherFailure, match="release_held"):
        launcher._check_release_hold(str(tmp_path), core, crosswalk_release="release-1")
    hold.chmod(0o600)
    value["allow"] = ["crosswalk"]
    hold.write_text(json.dumps(value), encoding="utf-8")
    hold.chmod(0o400)
    with pytest.raises(launcher._LauncherFailure, match="release_held"):
        launcher._check_release_hold(str(tmp_path), core, crosswalk_release="other")
    launcher._check_release_hold(str(tmp_path), core, crosswalk_release="release-1")
    with pytest.raises(launcher._LauncherFailure, match="migration_lease_required"):
        launcher._verify_checked_sources(None, SimpleNamespace(writer="sync", maintenance=True), crosswalk=True)


@pytest.mark.parametrize("args", [
    ["crosswalk-rows", "--manifest", "unused"],
    ["crosswalk-verify", "--manifest", "unused"],
    ["crosswalk-stage-tree", "--manifest", "unused", "--journal", "unused", "--receipt", "unused"],
])
def test_crosswalk_commands_refuse_anchor_free_runtime(tmp_path, capsys, args):
    (tmp_path / "install.json").write_text('{}', encoding="utf-8")
    assert launcher.main(args, runtime=tmp_path) == 2
    assert "no crosswalk anchor installed" in capsys.readouterr().err


def test_direct_core_lease_fenced_while_held(tmp_path, monkeypatch):
    fixture = load("ace_hold_lease_fixture", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        checked = fixture.core
        hold = workspace.runtime / "release-hold.json"
        value = {"schema": "knowledge-release-hold/1", "release_id": "operator",
                 "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}
        with checked.write_lease(workspace.runtime, "daily") as lease:
            hold.write_text(json.dumps(value), encoding="utf-8")
            hold.chmod(0o400)
            with pytest.raises(checked.KnowledgeError, match="release held"):
                checked.require_lease(lease, lease.vault, "daily")
        for writer in ("daily", "daily-project", "capture", "compiler", "sync"):
            with pytest.raises(checked.KnowledgeError, match="release held"):
                with checked.write_lease(workspace.runtime, writer):
                    pass
        hold.unlink()
        with checked.write_lease(workspace.runtime, "daily") as lease:
            checked.require_lease(lease, lease.vault, "daily")
    finally:
        workspace.close()


@pytest.mark.parametrize("mutation", [
    lambda value: {**value, "held_at": "not-a-timeZ"},
    lambda value: {**value, "held_at": "2026-02-30T00:00:00Z"},
    lambda value: {**value, "held_at": "2026-12-05T00:00:00+00:00"},
    lambda value: {**value, "allow": ["installer-stage", "crosswalk"]},
    lambda value: {**value, "allow": ["crosswalk", "crosswalk"]},
    lambda value: {**value, "allow": ["crosswalk", "site_release"]},
    lambda value: {**value, "release_id": "../invalid"},
    lambda value: {**value, "extra": True},
])
def test_release_hold_invalid_schema_rejected_by_core_and_launcher(tmp_path, mutation):
    value = {"schema": "knowledge-release-hold/1", "release_id": "cutover-1",
             "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk", "installer-stage"]}
    hold = tmp_path / "release-hold.json"
    hold.write_text(json.dumps(mutation(value)), encoding="utf-8")
    hold.chmod(0o400)
    with pytest.raises(core.KnowledgeError, match="release hold invalid"):
        core._lease_hold_check(str(tmp_path), {"crosswalk": {"release_id": "cutover-1"}}, "crosswalk")
    with pytest.raises(launcher._LauncherFailure, match="release_held"):
        launcher._check_release_hold(str(tmp_path), core, crosswalk_release="cutover-1")


def test_release_hold_duplicate_keys_mode_and_symlink_are_rejected(tmp_path):
    hold = tmp_path / "release-hold.json"
    hold.write_text('{"schema":"knowledge-release-hold/1","release_id":"cutover",'
                    '"held_at":"2026-12-05T00:00:00Z","allow":["crosswalk"],"allow":["crosswalk"]}')
    hold.chmod(0o400)
    with pytest.raises(core.KnowledgeError, match="release hold invalid"):
        core.read_release_hold(hold)
    with pytest.raises(launcher._LauncherFailure, match="release_held"):
        launcher._check_release_hold(str(tmp_path), core, crosswalk_release="cutover")
    hold.chmod(0o600)
    hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": "cutover",
                                "held_at": "2026-12-05T00:00:00.123456Z", "allow": ["crosswalk"]}))
    with pytest.raises(core.KnowledgeError, match="release hold invalid"):
        core.read_release_hold(hold)
    hold.chmod(0o400)
    assert core.read_release_hold(hold)["release_id"] == "cutover"
    link = tmp_path / "link"
    link.symlink_to(hold)
    with pytest.raises(core.KnowledgeError, match="release hold invalid"):
        core.read_release_hold(link)


def test_release_hold_fifo_is_rejected_without_waiting(tmp_path):
    fifo = tmp_path / "hold-fifo"
    os.mkfifo(fifo, 0o400)
    code = ("import importlib.util,sys; p=sys.argv[1]; s=importlib.util.spec_from_file_location('hold_core',p); "
            "m=importlib.util.module_from_spec(s); sys.modules[s.name]=m; s.loader.exec_module(m); "
            "m.read_release_hold(sys.argv[2])")
    result = subprocess.run([sys.executable, "-c", code, str(ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"), str(fifo)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert "release hold invalid" in result.stderr


def test_daily_log_marker_and_collision():
    path = "Calendar/Logs/261205.md"
    text = "<!-- daily:log:261205 -->\ndetail\n"
    assert core._validate_patch(path, "daily", None, text, "create") == ["daily:log"]
    with pytest.raises(core.KnowledgeError):
        core._validate_patch(path, "daily", "owner content\n", text, "patch")
    with pytest.raises(core.KnowledgeError):
        core._validate_patch(path, "daily", None, text.replace("261205", "261204"), "create")


def test_daily_project_writer_has_effort_authority_only():
    path = "Efforts/On/Example/_index.md"
    before = "---\ntype: project\ntitle: Example\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Example\n\n## Weekly Log\nOld\n\n## Authored\nKeep\n"
    after = before.replace("Old", "New")
    assert core._validate_patch(path, "daily-project", before, after, "patch") == ["daily:project-weekly-log"]
    with pytest.raises(core.KnowledgeError):
        core._validate_patch(path, "daily-project", before, after.replace("Keep", "Lost"), "patch")
    with pytest.raises(core.KnowledgeError, match="restricted"):
        core._validate_patch("Calendar/Daily/26-12/261205.md", "daily-project", None, note(), "create")
    with pytest.raises(core.KnowledgeError, match="restricted"):
        core._validate_patch("Calendar/Logs/261205.md", "daily-project", None, "<!-- daily:log:261205 -->\n", "create")
    with pytest.raises(core.KnowledgeError):
        core._validate_patch(core.ACE_PATHS["aliases"], "daily-project", None, "{}\n", "create")
    args = launcher._make_parser().parse_args(["apply", "--writer", "daily-project", "--manifest", "m", "--journal", "j", "--receipt", "r"])
    assert args.writer == "daily-project"


def test_daily_project_manifest_needs_no_date_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_git_head", lambda root: None)
    root = str(tmp_path.resolve())
    lease = SimpleNamespace(release="r", vault=root)
    relative = "Efforts/On/Example/_index.md"
    before = "---\ntype: project\ntitle: Example\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Example\n\n## Weekly Log\nOld\n"
    after = before.replace("Old", "New")
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(before, encoding="utf-8")
    entry = {"path": relative, "operation": "patch", "regions": ["daily:project-weekly-log"],
             "before_sha256": core.hash_bytes(before.encode()), "after_sha256": core.hash_bytes(after.encode()),
             "protected_sha256": core.protected_digest(relative, before, "daily-project"), "content": after}
    manifest = {"schema": core.SCHEMA, "release": "r", "run_id": "x", "root": root,
                "baseline": None, "writer": "daily-project", "files": [entry], "moves": [], "conflicts": []}
    files, moves, _ = core._validated_manifest_core(root, manifest, lease, None)
    assert len(files) == 1 and not moves


def test_capture_append_is_type_selected_outside_sources():
    text = "---\ntype: capture\norigin: web\nsource: https://example.org\n---\n# Source\n"
    assert core._validate_capture("Atlas/Notes/learning/item.md", text, text + "More\n", "patch") == ["capture:append"]
    with pytest.raises(core.KnowledgeError):
        core._validate_capture("Atlas/Notes/learning/item.md", None, text, "create")


def test_migration_does_not_promote_or_replace_semantic_types():
    original = "---\ntype: wiki\ntitle: Original\n---\nBody\n"
    with pytest.raises(core.KnowledgeError, match="preserve.*semantic type"):
        core._validate_migration("Atlas/Notes/a.md", original, original.replace("type: wiki", "type: topic"))
    untyped = "---\ntitle: Original\n---\nBody\n"
    with pytest.raises(core.KnowledgeError, match="preserve.*semantic type"):
        core._validate_migration("Atlas/Notes/a.md", untyped, untyped.replace("title:", "type: topic\ntitle:"))


def test_mapped_notes_index_keeps_index_semantics():
    text = "---\ntype: index\ntitle: Index\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Index\n"
    errors, _ = core._lint_one(core.ACE_PATHS["notes_index"], text)
    assert "type:index-reserved-path" not in errors
    errors, _ = core._lint_one("Atlas/Notes/other.md", text)
    assert "type:index-reserved-path" in errors


def test_compiler_appends_hash_bound_history_and_rejects_tampering():
    current = "Old summary\n"
    metadata = {"type": "topic", "title": "Agent Design", "date": "2026-12-05", "aliases": [], "tags": [],
                "date_compiled": "2026-12-04", "compiled_from": [], "summary_hash": core.hash_bytes(current.encode()),
                "input_digest": core.input_digest([])}
    before = "---\n" + core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent Design\n\n<!-- knowledge:current:start -->\n" + current + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
    after = compiler._topic_after("Atlas/Notes/ai/Agent.md", before, {"current_markdown": "New summary\n"},
                                  {"source_refs": [], "input_digest": core.input_digest([])}, "stale", core)
    assert "managed:history-append" in core._validate_compiler_diff("Atlas/Notes/ai/Agent.md", before, after)
    updated, _ = core.parse_note(after)
    assert updated["history_bindings"]["r000001"]["status"] == "bound"
    assert "history_bindings" not in core.project_metadata("Atlas/Notes/ai/Agent.md", updated, {})
    bad = core.patch_frontmatter(after, {"history_bindings": {"r000001": {**updated["history_bindings"]["r000001"], "revision_sha256": "0" * 64}}})
    with pytest.raises(core.KnowledgeError, match="hash mismatch"):
        core._validate_topic_history(bad, core._metadata(bad), core.managed_blocks(bad))
    missing = core.patch_frontmatter(after, {"history_bindings": {}})
    with pytest.raises(core.KnowledgeError, match="bindings"):
        core._validate_topic_history(missing, core._metadata(missing), core.managed_blocks(missing))


def test_compiler_exposes_exact_semantic_context_to_migration(tmp_path):
    path = "Atlas/Notes/ai/Agent.md"
    metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                "date_compiled": None, "compiled_from": [], "summary_hash": core.hash_bytes(b""),
                "input_digest": core.input_digest([])}
    note = "---\n" + core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n\nAuthored text.\n<!-- knowledge:current:start -->\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(note, encoding="utf-8")
    contexts = {}
    targets, states = compiler._build(tmp_path, core, contexts)
    assert states[path] == "uncompiled"
    assert targets[path]["input_digest"] == core.input_digest(targets[path]["source_refs"], contexts[path])


def test_compiler_withholds_history_without_proved_source_closure(tmp_path):
    source = tmp_path / "Atlas/Sources/ai/a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: capture\ntitle: Source\n---\n# Evidence\n", encoding="utf-8")
    ref = core.make_source_ref(tmp_path, "Atlas/Sources/ai/a.md", {"kind": "whole"})
    old_summary = "Old summary\n"
    meta = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
            "date_compiled": "2026-12-04", "compiled_from": [ref], "summary_hash": core.hash_bytes(old_summary.encode()),
            "input_digest": core.input_digest([ref])}
    before = "---\n" + core.yaml.safe_dump(meta, sort_keys=False) + "---\n# Agent\n\n<!-- knowledge:current:start -->\n" + old_summary + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
    after = compiler._topic_after("Atlas/Notes/ai/Agent.md", before, {"current_markdown": "New summary\n"},
                                  {"source_refs": [], "input_digest": core.input_digest([])}, "stale", core)
    core._validate_compiler_diff("Atlas/Notes/ai/Agent.md", before, after)
    binding = core._metadata(after)["history_bindings"]["r000001"]
    assert binding["status"] == "unavailable" and binding["reason"] == "source-closure-unverified"
    projection = core.project_document("Atlas/Notes/ai/Agent.md", after, {"Atlas/Sources/ai/a.md": {"names": ["Source"], "visible_anchors": []}})
    assert "Old summary" not in "".join(section["text"] for section in projection["sections"])


def test_compiler_never_resolves_an_old_path_not_in_current_sources(tmp_path):
    source = tmp_path / "Atlas/Sources/ai/a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: capture\ntitle: Source\n---\n# Evidence\n", encoding="utf-8")
    ref = core.make_source_ref(tmp_path, "Atlas/Sources/ai/a.md", {"kind": "whole"})
    ref["path"] = "Capture/stale.md"
    ref["document_id"] = "vault:Capture/stale.md"
    summary = "Old summary\n"
    meta = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
            "date_compiled": "2026-12-04", "compiled_from": [ref], "summary_hash": core.hash_bytes(summary.encode()),
            "input_digest": core.input_digest([ref])}
    before = "---\n" + core.yaml.safe_dump(meta, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\n" + summary + "<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
    forbidden = SimpleNamespace(recorded_snapshot_for_refs=lambda *args: pytest.fail("opened stale provenance"))
    result = compiler._topic_after("Atlas/Notes/ai/Agent.md", before, {"current_markdown": "New\n"},
                                   {"source_refs": [], "input_digest": core.input_digest([])}, "stale", core,
                                   {"index": forbidden, "connection": None, "lease": None})
    assert core._metadata(result)["history_bindings"]["r000001"]["status"] == "unavailable"
    assert "Capture/stale.md" in core.managed_blocks(result)["history"]["content"]


def test_crosswalk_ref_proof_and_semantic_digest_fail_closed(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old_path = "Atlas/Sources/ai/26-12/261205_capture.md"
    new_path = "Atlas/Sources/ai/26-12/261205_relocated.md"
    text = "---\ntype: capture\ntitle: Capture\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Evidence\n\nExact source text.\n"
    for root, relative in ((old, old_path), (new, new_path)):
        path = root / relative
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    ref = core.make_source_ref(old, old_path, {"kind": "whole"})
    ref["observed_at"] = "2026-01-01T00:00:00Z"
    context_hash = core.hash_bytes(b"verified context")
    mapping = {old_path: new_path}
    translated = crosswalk.relocate_source_ref(str(old), str(new), ref, mapping, core, core,
                                              old_context_sha256=context_hash, new_context_sha256=context_hash)
    assert translated["path"] == new_path and translated["section_sha256"] == ref["section_sha256"]
    assert translated["observed_at"] == ref["observed_at"]
    assert crosswalk.relocate_source_ref(str(old), str(new), ref, mapping, core, core,
                                        old_context_sha256=context_hash, new_context_sha256=context_hash) == translated
    context = {"topic_path": old_path, "topic_metadata": {}, "source_metadata": [], "authored_context": []}
    new_context = crosswalk.translate_semantic_context(context, mapping, {})
    digest = core.input_digest([ref], context)
    assert crosswalk.recompute_semantic_digest([ref], [translated], context, new_context, digest, core, core, mapping) == core.input_digest([translated], new_context)
    with pytest.raises(crosswalk.CrosswalkError, match="context"):
        crosswalk.recompute_semantic_digest([ref], [translated], context, {"semantic": "changed"}, digest, core, core, mapping)
    with pytest.raises(crosswalk.CrosswalkError, match="context"):
        crosswalk.relocate_source_ref(str(old), str(new), ref, mapping, core, core, old_context_sha256=context_hash, new_context_sha256="0" * 64)
    denied = new / "Atlas/Notes/.git/hidden.md"
    denied.parent.mkdir(parents=True)
    denied.write_text(text, encoding="utf-8")
    with pytest.raises(crosswalk.CrosswalkError, match="destination source unavailable"):
        crosswalk.relocate_source_ref(str(old), str(new), ref, {old_path: "Atlas/Notes/.git/hidden.md"}, core, core,
                                      old_context_sha256=context_hash, new_context_sha256=context_hash)
    symlink = new / "Atlas/Sources/ai/link.md"
    symlink.symlink_to(new / new_path)
    with pytest.raises(crosswalk.CrosswalkError, match="unsafe"):
        crosswalk.relocate_source_ref(str(old), str(new), ref, {old_path: "Atlas/Sources/ai/link.md"}, core, core,
                                      old_context_sha256=context_hash, new_context_sha256=context_hash)
    (new / new_path).write_text(text.replace("Exact source text.", "Different source text."), encoding="utf-8")
    with pytest.raises(crosswalk.CrosswalkError, match="evidence changed"):
        crosswalk.relocate_source_ref(str(old), str(new), ref, mapping, core, core, old_context_sha256=context_hash, new_context_sha256=context_hash)


def test_crosswalk_native_revision_requires_exact_pin():
    text = "Pinned native evidence"
    record = {"text": text, "section_sha256": core.hash_bytes(text.encode())}
    encoded = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    pin = core.hash_bytes(encoded)
    ref = {"document_id": "telegram/42/7", "path": None, "locator": {"kind": "native"}, "file_sha256": None,
           "section_sha256": record["section_sha256"], "parser": "native", "urls": [], "published_at": None, "observed_at": None}
    assert crosswalk.relocate_source_ref("/old", "/new", ref, {}, core, core, old_context_sha256="", new_context_sha256="", native_record=record, native_pin=pin) == ref
    with pytest.raises(crosswalk.CrosswalkError, match="pin mismatch"):
        crosswalk.relocate_source_ref("/old", "/new", ref, {}, core, core, old_context_sha256="", new_context_sha256="", native_record=record, native_pin="0" * 64)


DOCUMENTS_SCHEMA = ("CREATE TABLE documents(document_id TEXT PRIMARY KEY, path TEXT, kind TEXT, "
                    "semantic_type TEXT, title TEXT, date TEXT, aliases_json TEXT, metadata_json TEXT, "
                    "file_sha256 TEXT, policy_sha256 TEXT, current_native_sha256 TEXT);")


def test_crosswalk_copied_index_rows_reject_drift_and_extras():
    def database():
        connection = sqlite3.connect(":memory:")
        connection.executescript(DOCUMENTS_SCHEMA + """
            CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT);
            CREATE TABLE native_revisions(document_id TEXT, normalized_sha256 TEXT, record_json TEXT);
            INSERT INTO source_snapshots VALUES ('old', 'original');
            INSERT INTO native_revisions VALUES ('telegram/1/2', 'pin', 'record');
            INSERT INTO documents VALUES ('telegram/1/2', 'path', 'telegram', 'type', 'title', 'date',
                                          'aliases', 'metadata', 'file', 'policy', 'pin');
        """)
        return connection
    original, destination = database(), database()
    destination.execute("INSERT INTO source_snapshots VALUES ('new', 'relocated')")
    destination.execute("UPDATE documents SET policy_sha256='new-policy'")
    crosswalk._verify_copied_index_rows(original, destination, {"old": "new"})
    for column in ("document_id", "path", "kind", "semantic_type", "title", "date", "aliases_json",
                   "metadata_json", "file_sha256", "current_native_sha256"):
        destination.execute(f"UPDATE documents SET {column}={column} || '-changed'")
        with pytest.raises(crosswalk.CrosswalkError, match="native rows"):
            crosswalk._verify_copied_index_rows(original, destination, {"old": "new"})
        with pytest.raises(core.KnowledgeError, match="native rows"):
            core._crosswalk_original_rows(destination, original, {"new"}, "new-policy")
        destination.execute(f"UPDATE documents SET {column}=substr({column}, 1, length({column}) - 8)")
    destination.execute("UPDATE source_snapshots SET payload_json='tampered' WHERE input_digest='old'")
    with pytest.raises(crosswalk.CrosswalkError, match="snapshot rows"):
        crosswalk._verify_copied_index_rows(original, destination, {"old": "new"})
    destination.execute("UPDATE source_snapshots SET payload_json='original' WHERE input_digest='old'")
    destination.execute("INSERT INTO source_snapshots VALUES ('extra', 'unproved')")
    with pytest.raises(crosswalk.CrosswalkError, match="snapshot rows"):
        crosswalk._verify_copied_index_rows(original, destination, {"old": "new"})
    destination.execute("DELETE FROM source_snapshots WHERE input_digest='extra'")
    destination.execute("UPDATE native_revisions SET record_json='tampered'")
    with pytest.raises(crosswalk.CrosswalkError, match="native rows"):
        crosswalk._verify_copied_index_rows(original, destination, {"old": "new"})
    original.close()
    destination.close()


def test_crosswalk_original_rows_rejects_uninstalled_policy():
    original, live = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
    for db in (original, live):
        db.executescript(DOCUMENTS_SCHEMA + """
            CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT);
            CREATE TABLE native_revisions(document_id TEXT, normalized_sha256 TEXT, record_json TEXT);
            INSERT INTO documents VALUES ('id', 'path', 'telegram', 'type', 'title', 'date',
                                          'aliases', 'metadata', 'file', 'historical', 'pin');
        """)
    live.execute("UPDATE documents SET policy_sha256='installed'")
    digest = core._crosswalk_original_rows(live, original, set(), 'installed')
    live.execute("UPDATE documents SET policy_sha256='arbitrary'")
    with pytest.raises(core.KnowledgeError, match="policy"):
        core._crosswalk_original_rows(live, original, set(), 'installed')
    live.execute("UPDATE documents SET policy_sha256='installed'")
    assert core._crosswalk_original_rows(live, original, set(), 'installed') == digest


def test_crosswalk_row_role_does_not_depend_on_database_occupancy(tmp_path):
    project = str(tmp_path)
    mac = SimpleNamespace(project_root=project, source_root=project + '/oci-gajaeway/knowledge',
                          runtime=project + '/var/knowledge/runtime', writer='migration', maintenance=True,
                          db=project + '/var/knowledge/runtime/data/index.db')
    writer = SimpleNamespace(project_root=project, source_root=project + '/.knowledge/code',
                             runtime=project + '/.knowledge', writer='migration', maintenance=True,
                             db=project + '/writer.db')
    with sqlite3.connect(writer.db) as db:
        db.execute("CREATE TABLE source_snapshots(input_digest TEXT, payload_json TEXT)")
        assert core._crosswalk_rows_applicable(writer)
        db.execute("INSERT INTO source_snapshots VALUES ('historical', 'payload')")
        assert core._crosswalk_rows_applicable(writer)
        db.execute("DELETE FROM source_snapshots")
    assert not core._crosswalk_rows_applicable(mac)
    assert core._crosswalk_rows_applicable(writer)
    mac.db = writer.db
    with pytest.raises(core.KnowledgeError, match="index binding mismatch"):
        core._crosswalk_rows_applicable(mac)


def test_crosswalk_installed_policy_matches_index_implementation(monkeypatch):
    primary = load("ace_crosswalk_primary_policy", ROOT / "oci-gajaeway/knowledge/research-index/primary_sources.py")
    files = {path: core.hash_bytes((ROOT / "oci-gajaeway/knowledge" / path).read_bytes()) for path in
             ("vault-pipeline/vault.py", "research-index/primary_sources.py", "research-index/index.py")}
    monkeypatch.setattr(core, "_runtime_documents", lambda *args: ({"files": files}, {}))
    assert core._crosswalk_policy_sha256(SimpleNamespace(runtime="unused")) == index._policy_sha256(core, primary)
    del files["research-index/index.py"]
    with pytest.raises(core.KnowledgeError, match="policy is unavailable"):
        core._crosswalk_policy_sha256(SimpleNamespace(runtime="unused"))


def test_crosswalk_published_rejects_empty_writer_without_receipt(tmp_path, monkeypatch):
    project = str(tmp_path)
    runtime = tmp_path / ".knowledge"
    runtime.mkdir()
    db = runtime / "index.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE source_snapshots(input_digest TEXT, payload_json TEXT)")
    lease = SimpleNamespace(project_root=project, source_root=project + "/.knowledge/code",
                            runtime=str(runtime), db=str(db), writer="migration", maintenance=True)
    manifest = {"pins": {"final_tree": "tree"}, "note_plans": [], "relocated_payload_sha256": {}}
    monkeypatch.setattr(core, "_require_crosswalk_hold", lambda *args: None)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "verify_crosswalk_manifest", lambda *args: {})
    monkeypatch.setattr(core, "_crosswalk_index_tree", lambda *args: ("tree", {}))
    monkeypatch.setattr(core, "_git_head", lambda *args: "commit")
    monkeypatch.setattr(core.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="tree\n"))
    with pytest.raises(core.KnowledgeError, match="row receipt unavailable"):
        core.verify_crosswalk_published(project, manifest, lease)


def test_crosswalk_rows_atomic_replay_inverse_and_tamper(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    evidence = runtime / "crosswalk-evidence"
    evidence.mkdir(parents=True)
    original = evidence / "original-index.db"
    live = tmp_path / "live.db"
    for path in (original, live):
        with sqlite3.connect(path) as db:
            db.executescript(DOCUMENTS_SCHEMA + """
                CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT);
                CREATE TABLE native_revisions(document_id TEXT, normalized_sha256 TEXT, record_json TEXT);
                INSERT INTO source_snapshots VALUES ('old', 'original');
                INSERT INTO documents VALUES ('telegram/1/2', 'path', 'telegram', 'type', 'title', 'date',
                                              'aliases', 'metadata', 'file', 'policy', 'pin');
            """)
    rows = {"a" * 64: '{"value":1}', "b" * 64: '{"value":2}'}
    hashes = {key: core.hash_bytes(value.encode()) for key, value in rows.items()}
    manifest = {"relocated_payload_sha256": hashes}
    manifest_hash = core.hash_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_require_crosswalk_hold", lambda *args: None)
    monkeypatch.setattr(core, "_crosswalk_rows_applicable", lambda *args: True)
    monkeypatch.setattr(core, "_crosswalk_policy_sha256", lambda *args: "new-policy")
    monkeypatch.setattr(core, "verify_crosswalk_manifest", lambda *args, **kwargs: {"manifest_sha256": manifest_hash, "_rows": dict(rows)})
    lease = SimpleNamespace(writer="migration", maintenance=True, vault=str(tmp_path), runtime=str(runtime),
                            db=str(live), release="r", epoch="e", crosswalk_sha256="a" * 64)
    with sqlite3.connect(live) as db:
        db.execute("DELETE FROM source_snapshots")
    with pytest.raises(core.KnowledgeError, match="crosswalk rows not applicable to this index"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    with pytest.raises(core.KnowledgeError, match="installed row receipt required"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)
    assert not (runtime / "state/crosswalk-rows.json").exists()
    with sqlite3.connect(live) as db:
        db.execute("INSERT INTO source_snapshots VALUES ('unexpected', 'other')")
    with pytest.raises(core.KnowledgeError, match="original snapshot rows changed"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    assert not (runtime / "state/crosswalk-rows.json").exists()
    with sqlite3.connect(live) as db:
        db.execute("DELETE FROM source_snapshots")
        db.execute("INSERT INTO source_snapshots VALUES ('old', 'original')")
    with sqlite3.connect(live) as db:
        db.execute("UPDATE documents SET policy_sha256='new-policy'")
    for column in ("file_sha256", "current_native_sha256"):
        with sqlite3.connect(live) as db:
            db.execute(f"UPDATE documents SET {column}={column} || '-changed'")
        with pytest.raises(core.KnowledgeError, match="original native rows changed"):
            core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
        with sqlite3.connect(live) as db:
            db.execute(f"UPDATE documents SET {column}=substr({column}, 1, length({column}) - 8)")
    with sqlite3.connect(live) as db:
        db.execute("CREATE TRIGGER crash_insert BEFORE INSERT ON source_snapshots WHEN NEW.input_digest LIKE 'b%' BEGIN SELECT RAISE(ABORT, 'crash'); END")
    with pytest.raises(sqlite3.IntegrityError, match="crash"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    with sqlite3.connect(live) as db:
        assert db.execute("SELECT input_digest FROM source_snapshots").fetchall() == [("old",)]
        db.execute("DROP TRIGGER crash_insert")
    write_private = core._write_private_json_atomic
    def interrupt_after_commit(path, value):
        if value["state"] == "installed":
            raise OSError("crash after database commit")
        write_private(path, value)
    monkeypatch.setattr(core, "_write_private_json_atomic", interrupt_after_commit)
    with pytest.raises(OSError, match="after database commit"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    monkeypatch.setattr(core, "_write_private_json_atomic", write_private)
    receipt = core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    assert receipt["state"] == "installed" and receipt["rows"] == hashes
    with sqlite3.connect(live) as db:
        db.execute("UPDATE documents SET policy_sha256='another-policy'")
    with pytest.raises(core.KnowledgeError, match="policy mismatch"):
        core._crosswalk_check_rows_receipt(lease, manifest)
    with sqlite3.connect(live) as db:
        db.execute("UPDATE documents SET policy_sha256='new-policy'")
    receipt_path = runtime / "state/crosswalk-rows.json"
    assert receipt_path.stat().st_mode & 0o777 == 0o400
    assert core.crosswalk_materialize_rows(str(tmp_path), manifest, lease) == receipt
    assert core._crosswalk_check_rows_receipt(lease, manifest) == receipt
    receipt_path.chmod(0o600)
    tampered = {**receipt, "rows": {}}
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    receipt_path.chmod(0o400)
    with pytest.raises(core.KnowledgeError, match="receipt binding mismatch"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)
    receipt_path.chmod(0o600)
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    receipt_path.chmod(0o400)
    def interrupt_inverse_after_commit(path, value):
        if value["state"] == "rolled-back":
            raise OSError("inverse crash after database commit")
        write_private(path, value)
    monkeypatch.setattr(core, "_write_private_json_atomic", interrupt_inverse_after_commit)
    with pytest.raises(OSError, match="inverse crash"):
        core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)
    monkeypatch.setattr(core, "_write_private_json_atomic", write_private)
    assert core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)["state"] == "rolled-back"
    assert core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)["state"] == "rolled-back"
    with sqlite3.connect(live) as db:
        assert db.execute("SELECT input_digest FROM source_snapshots").fetchall() == [("old",)]


@pytest.fixture
def crosswalk_rebind_case(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    evidence = runtime / "crosswalk-evidence"
    evidence.mkdir(parents=True)
    original = evidence / "original-index.db"
    live = tmp_path / "live.db"
    for path in (original, live):
        with sqlite3.connect(path) as db:
            db.executescript(DOCUMENTS_SCHEMA + """
                CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT);
                CREATE TABLE native_revisions(document_id TEXT, normalized_sha256 TEXT, record_json TEXT);
                INSERT INTO source_snapshots VALUES ('old', 'original');
            """)
    rows = {"a" * 64: '{"value":1}', "b" * 64: '{"value":2}'}
    pins = {key: "a" * 64 for key in ("old_bundle_sha256", "v1_bundle_sha256", "old_overlay_sha256",
            "new_overlay_sha256", "index_sha256", "scripts_manifest_sha256", "path_manifest_sha256",
            "old_core_sha256", "old_index_sha256", "link_rewriter_sha256", "path_mapper_sha256")}
    pins.update({"old_commit": "b" * 40, "new_tree": "c" * 40, "final_tree": "d" * 40, "overlay_exclusions": []})
    manifest = {"pins": pins, "note_plans": [],
                "relocated_payload_sha256": {key: core.hash_bytes(value.encode()) for key, value in rows.items()}}
    manifest_hash = core.hash_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    install = {"crosswalk": {"release_id": "hold", "verifier_version": "crosswalk-proof/1",
                             "manifest_sha256": manifest_hash, "pins": dict(manifest["pins"])}}
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_require_crosswalk_hold", lambda *args: None)
    monkeypatch.setattr(core, "_crosswalk_rows_applicable", lambda *args: True)
    monkeypatch.setattr(core, "_crosswalk_policy_sha256", lambda *args: "new-policy")
    monkeypatch.setattr(core, "_runtime_documents", lambda *args: (install, {}))
    monkeypatch.setattr(core, "verify_crosswalk_manifest", lambda *args, **kwargs: {"manifest_sha256": manifest_hash, "_rows": dict(rows)})
    lease = SimpleNamespace(writer="migration", maintenance=True, vault=str(tmp_path), runtime=str(runtime),
                            db=str(live), release="old-release", epoch=16,
                            crosswalk_sha256=core._crosswalk_anchor_sha256(install))
    receipt = core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)
    lease.release, lease.epoch = "new-release", 17
    return SimpleNamespace(root=str(tmp_path), runtime=runtime, original=original, live=live, rows=rows,
                           manifest=manifest, install=install, lease=lease, receipt=receipt)


def test_crosswalk_rows_rebind_preserves_receipt_and_rows(crosswalk_rebind_case, monkeypatch):
    case = crosswalk_rebind_case
    path = case.runtime / "state/crosswalk-rows.json"
    old_bytes = path.read_bytes()
    archive = Path(str(path) + ".rebound-16.json")
    with sqlite3.connect(case.live) as db:
        db.executescript("""
            CREATE TRIGGER no_insert BEFORE INSERT ON source_snapshots BEGIN SELECT RAISE(ABORT, 'unexpected insert'); END;
            CREATE TRIGGER no_delete BEFORE DELETE ON source_snapshots BEGIN SELECT RAISE(ABORT, 'unexpected delete'); END;
            CREATE TRIGGER no_update BEFORE UPDATE ON source_snapshots BEGIN SELECT RAISE(ABORT, 'unexpected update'); END;
        """)
    rebound = core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)
    assert rebound == {**case.receipt, "release": "new-release", "epoch": 17}
    assert archive.read_bytes() == old_bytes
    assert archive.stat().st_mode & 0o777 == 0o400
    assert core._crosswalk_check_rows_receipt(case.lease, case.manifest) == rebound
    assert core.crosswalk_materialize_rows(case.root, case.manifest, case.lease) == rebound
    assert archive.read_bytes() == old_bytes
    (case.runtime / "crosswalk-evidence/manifest.json").write_text(json.dumps(case.manifest), encoding="utf-8")
    monkeypatch.setattr(core, "_git_head", lambda *args: "commit")
    monkeypatch.setattr(core, "_crosswalk_index_tree", lambda *args: (case.manifest["pins"]["final_tree"], {}))
    monkeypatch.setattr(core.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=case.manifest["pins"]["final_tree"] + "\n"))
    assert core.verify_crosswalk_published(case.root, case.manifest, case.lease)["rows"] == rebound["rows"]
    assert core._daily_target_commit(case.lease) == "commit"


def test_crosswalk_rows_rebind_recovers_after_archive(crosswalk_rebind_case, monkeypatch):
    case = crosswalk_rebind_case
    path = case.runtime / "state/crosswalk-rows.json"
    old_bytes = path.read_bytes()
    write_private = core._write_private_json_atomic
    def interrupt(path, receipt):
        raise OSError("interrupted after archive")
    monkeypatch.setattr(core, "_write_private_json_atomic", interrupt)
    with pytest.raises(OSError, match="interrupted after archive"):
        core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)
    assert path.read_bytes() == old_bytes
    assert Path(str(path) + ".rebound-16.json").read_bytes() == old_bytes
    monkeypatch.setattr(core, "_write_private_json_atomic", write_private)
    assert core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)["epoch"] == 17


def test_crosswalk_rows_rebind_rejects_changed_anchor_release_id(crosswalk_rebind_case):
    case = crosswalk_rebind_case
    case.install["crosswalk"]["release_id"] = "other-hold"
    case.lease.crosswalk_sha256 = core._crosswalk_anchor_sha256(case.install)
    with pytest.raises(core.KnowledgeError, match="binding mismatch"):
        core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)


@pytest.mark.parametrize("drift", ["manifest", "db", "rows", "anchor_hash", "anchor_pins", "original_digest",
                                   "payload", "missing_row", "all_rows", "extra_row", "receipt_state", "archive"])
def test_crosswalk_rows_rebind_refuses_drift(crosswalk_rebind_case, drift):
    case = crosswalk_rebind_case
    path = case.runtime / "state/crosswalk-rows.json"
    if drift in {"manifest", "db", "rows", "original_digest", "receipt_state"}:
        receipt = dict(case.receipt)
        if drift == "manifest":
            receipt["manifest_sha256"] = "0" * 64
        elif drift == "db":
            receipt["db"] += ".other"
        elif drift == "rows":
            receipt["rows"] = {}
        elif drift == "original_digest":
            receipt["original_before"] = receipt["original_after"] = "0" * 64
        else:
            receipt["state"] = "installing"
        core._write_private_json_atomic(str(path), receipt)
    elif drift == "anchor_hash":
        case.install["crosswalk"]["manifest_sha256"] = "0" * 64
    elif drift == "anchor_pins":
        case.install["crosswalk"]["pins"] = {"index_sha256": "different"}
    elif drift == "archive":
        archive = Path(str(path) + ".rebound-16.json")
        archive.write_text("different", encoding="utf-8")
        archive.chmod(0o400)
    else:
        with sqlite3.connect(case.live) as db:
            if drift == "payload":
                db.execute("UPDATE source_snapshots SET payload_json='changed' WHERE input_digest=?", ("a" * 64,))
            elif drift == "missing_row":
                db.execute("DELETE FROM source_snapshots WHERE input_digest=?", ("a" * 64,))
            elif drift == "all_rows":
                db.execute("DELETE FROM source_snapshots")
            else:
                db.execute("INSERT INTO source_snapshots VALUES ('extra', 'unexpected')")
    old_bytes = path.read_bytes()
    with pytest.raises(core.KnowledgeError):
        core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)
    assert path.read_bytes() == old_bytes
    with sqlite3.connect(case.live) as db:
        assert len(db.execute("SELECT * FROM source_snapshots").fetchall()) == (0 if drift == "all_rows" else 2 if drift == "missing_row" else 4 if drift == "extra_row" else 3)


def test_crosswalk_rows_inverse_after_rebind(crosswalk_rebind_case):
    case = crosswalk_rebind_case
    with pytest.raises(core.KnowledgeError, match="binding mismatch"):
        core.crosswalk_materialize_rows(case.root, case.manifest, case.lease, inverse=True)
    core.crosswalk_materialize_rows(case.root, case.manifest, case.lease)
    receipt = core.crosswalk_materialize_rows(case.root, case.manifest, case.lease, inverse=True)
    assert receipt["state"] == "rolled-back" and receipt["epoch"] == 17
    with sqlite3.connect(case.live) as db:
        assert db.execute("SELECT * FROM source_snapshots").fetchall() == [("old", "original")]
    assert Path(str(case.runtime / "state/crosswalk-rows.json") + ".rebound-16.json").exists()


def test_crosswalk_final_tree_derived_from_v1_bundle(tmp_path):
    runtime = tmp_path / "runtime"
    evidence = runtime / "crosswalk-evidence"
    evidence.mkdir(parents=True)
    bundle = evidence / "v1.bundle"
    bundle.write_bytes(base64.b64decode(SYNTHETIC_BASE_BUNDLE).replace(b"refs/crosswalk/old\n", b"refs/crosswalk/v1\n", 1))
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    def git(*args, input=None):
        return subprocess.run(["git", "-C", str(repo), *args], env=env, input=input, check=True, capture_output=True).stdout
    git("init", "-q")
    git("fetch", "-q", "--no-tags", str(bundle), "refs/crosswalk/v1")
    git("read-tree", "FETCH_HEAD")
    before_tree, tracked = core._crosswalk_index_tree(str(repo), env)
    path = "README"
    before = git("cat-file", "blob", tracked[path][1])
    after = b"new evidence\n"
    new_oid = git("hash-object", "-w", "--stdin", input=after).decode().strip()
    git("update-index", "--cacheinfo", tracked[path][0].decode(), new_oid, path)
    final_tree, _ = core._crosswalk_index_tree(str(repo), env)
    plan = {"path": path, "before_sha256": core.hash_bytes(before), "after_sha256": core.hash_bytes(after), "content": after.decode()}
    pins = {"new_tree": before_tree, "final_tree": final_tree}
    result, originals, derived = core._crosswalk_v1_tree(str(runtime), pins, [plan], set())
    assert derived == final_tree
    assert result == tracked and originals[path] == before
    with pytest.raises(core.KnowledgeError, match="final tree mismatch"):
        core._crosswalk_v1_tree(str(runtime), {**pins, "final_tree": "0" * 40}, [plan], set())
    with pytest.raises(core.KnowledgeError, match="unique tracked"):
        core._crosswalk_v1_tree(str(runtime), pins, [plan], {path})


def test_crosswalk_row_process_crash_rolls_back_open_transaction(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    evidence = runtime / "crosswalk-evidence"
    evidence.mkdir(parents=True)
    original, live = evidence / "original-index.db", tmp_path / "live.db"
    for path in (original, live):
        with sqlite3.connect(path) as db:
            db.executescript(DOCUMENTS_SCHEMA + "CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY,payload_json TEXT);"
                             "CREATE TABLE native_revisions(document_id TEXT, normalized_sha256 TEXT, record_json TEXT);"
                             "INSERT INTO source_snapshots VALUES ('old','original');")
    code = '''
import importlib.util, sys, os, json
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location("crash_core", sys.argv[1])
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)
root, runtime, db, action = sys.argv[2:]
core._Lease = SimpleNamespace
core.require_lease = lambda *args: None
core._require_crosswalk_hold = lambda *args: None
core._crosswalk_rows_applicable = lambda *args: True
core._crosswalk_policy_sha256 = lambda *args: "policy"
rows = {"b" * 64: "payload"}
manifest = {"relocated_payload_sha256": {"b" * 64: core.hash_bytes(b"payload")}}
manifest_hash = core.hash_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
core.verify_crosswalk_manifest = lambda *args, **kwargs: {"manifest_sha256": manifest_hash, "_rows": rows}
original_check = core._crosswalk_original_rows
calls = 0
def crash(*args):
    global calls
    calls += 1
    if calls == 2:
        os._exit(73)
    return original_check(*args)
core._crosswalk_original_rows = crash
lease = SimpleNamespace(writer="migration", maintenance=True, vault=root, runtime=runtime, db=db, release="r", epoch="e", crosswalk_sha256="a" * 64)
core.crosswalk_materialize_rows(root, manifest, lease, inverse=(action == "inverse"))
'''
    def crash(action):
        result = subprocess.run([sys.executable, "-c", code, str(ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py"),
                                 str(tmp_path), str(runtime), str(live), action], env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                                capture_output=True, check=False)
        assert result.returncode == 73, result.stderr.decode()
    crash("forward")
    with sqlite3.connect(live) as db:
        assert db.execute("SELECT input_digest FROM source_snapshots").fetchall() == [("old",)]
    receipt = json.loads((runtime / "state/crosswalk-rows.json").read_text())
    assert receipt["state"] == "installing"
    manifest = {"relocated_payload_sha256": {"b" * 64: core.hash_bytes(b"payload")}}
    manifest_hash = core.hash_bytes(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_require_crosswalk_hold", lambda *args: None)
    monkeypatch.setattr(core, "_crosswalk_rows_applicable", lambda *args: True)
    monkeypatch.setattr(core, "_crosswalk_policy_sha256", lambda *args: "policy")
    monkeypatch.setattr(core, "verify_crosswalk_manifest", lambda *args, **kwargs: {"manifest_sha256": manifest_hash, "_rows": {"b" * 64: "payload"}})
    lease = SimpleNamespace(writer="migration", maintenance=True, vault=str(tmp_path), runtime=str(runtime),
                            db=str(live), release="r", epoch="e", crosswalk_sha256="a" * 64)
    assert core.crosswalk_materialize_rows(str(tmp_path), manifest, lease)["state"] == "installed"
    crash("inverse")
    receipt = json.loads((runtime / "state/crosswalk-rows.json").read_text())
    assert receipt["state"] == "reversing"
    with sqlite3.connect(live) as db:
        assert set(row[0] for row in db.execute("SELECT input_digest FROM source_snapshots")) == {"old", "b" * 64}
    assert core.crosswalk_materialize_rows(str(tmp_path), manifest, lease, inverse=True)["state"] == "rolled-back"


def test_crosswalk_typed_edge_plan_recomputes_and_protects_note(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old_target, new_target = "Topic/old.md", "Atlas/Notes/new.md"
    for root, path in ((old, old_target), (new, new_target)):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("target", encoding="utf-8")
    before = "---\ntype: capture\ntopics:\n- Topic/old.md\n---\nprotected text\n"
    after = core.patch_frontmatter(before, {"topics": [new_target]})
    for root, path in ((old, "Capture/old.md"), (new, "Atlas/Sources/new.md")):
        owner = root / path
        owner.parent.mkdir(parents=True, exist_ok=True)
        owner.write_text(before, encoding="utf-8")
    plan = {"old_path": "Capture/old.md", "path": "Atlas/Sources/new.md",
            "before_sha256": core.hash_bytes(before.encode()), "after_sha256": core.hash_bytes(after.encode()),
            "content": after, "changes": {"typed_edges": {"topics": {"before": [old_target], "after": [new_target]}}}}
    mapping = {"Capture/old.md": "Atlas/Sources/new.md", old_target: new_target}
    assert crosswalk._verify_typed_edge_plan(str(old), str(new), mapping, plan, before.encode(), core) == (1, after)
    crosswalk._verify_typed_inventory({"Atlas/Sources/new.md"}, str(new), mapping, [plan], core, str(old))
    with pytest.raises(crosswalk.CrosswalkError, match="inventory does not match"):
        crosswalk._verify_typed_inventory({"Atlas/Sources/new.md"}, str(new), mapping, [], core, str(old))
    tampered = {**plan, "changes": {"typed_edges": {"topics": {"before": [old_target], "after": [old_target]}}}}
    with pytest.raises(crosswalk.CrosswalkError, match="translation mismatch"):
        crosswalk._verify_typed_edge_plan(str(old), str(new), mapping, tampered, before.encode(), core)
    with pytest.raises(crosswalk.CrosswalkError, match="unmapped"):
        crosswalk._verify_typed_edge_plan(str(old), str(new), {"Capture/old.md": "Atlas/Sources/new.md"}, plan, before.encode(), core)
    (old / "Capture/old.md").write_text(before.replace(old_target, "Topic/dropped.md"), encoding="utf-8")
    with pytest.raises(crosswalk.CrosswalkError, match="before proof mismatch"):
        crosswalk._verify_typed_edge_plan(str(old), str(new), mapping, plan, before.encode(), core)


def test_crosswalk_active_disposition_checks_reason_and_freshness(tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    old_note = old / "Topic/old.md"
    old_note.parent.mkdir(parents=True)
    old_note.write_text("---\ntype: topic\ninput_digest: old-digest\ncompiled_from: []\n---\n", encoding="utf-8")
    mapping = {"Topic/old.md": "Atlas/Notes/new.md"}
    active = [{"path": "Atlas/Notes/new.md",
               "reason": "source-closure-not-proved", "original_snapshot_id": "snapshot",
               "detail": {"closure_reasons": {"cited evidence changed": 1}}}]
    monkeypatch.setattr(index, "recorded_snapshot_for_refs", lambda *args: "snapshot")
    monkeypatch.setattr(crosswalk, "audit_snapshot", lambda *args: {"refs": [{"status": "unavailable", "reason": "cited evidence changed"}]})
    old_targets = {"Topic/old.md": {"input_digest": "old-digest"}}
    new_targets = {"Atlas/Notes/new.md": {"input_digest": "new-digest"}}
    old_states, new_states = {"Topic/old.md": "current-inputs"}, {"Atlas/Notes/new.md": "stale"}
    old_contexts, new_contexts = {"Topic/old.md": {}}, {"Atlas/Notes/new.md": {}}
    args = (None, str(old), str(new), mapping, core, core, index, index, SimpleNamespace(key=str.lower), SimpleNamespace(),
            old_targets, old_states, old_contexts, new_targets, new_states, new_contexts)
    result = crosswalk._verify_active_dispositions(active, *args)
    assert result[0]["old_input_digest"] == "old-digest" and result[0]["new_input_digest"] == "new-digest"
    altered = [{**active[0], "detail": {"closure_reasons": {"other": 1}}}]
    with pytest.raises(crosswalk.CrosswalkError, match="disposition proof"):
        crosswalk._verify_active_dispositions(altered, *args)
    old_states["Topic/old.md"] = "stale"
    old_targets["Topic/old.md"]["input_digest"] = "previously-stale-digest"
    result = crosswalk._verify_active_dispositions(active, *args)
    assert result[0]["old_freshness"] == "stale" and result[0]["new_freshness"] == "stale"
    new_states["Atlas/Notes/new.md"] = "current-inputs"
    with pytest.raises(crosswalk.CrosswalkError, match="freshness mismatch"):
        crosswalk._verify_active_dispositions(active, *args)


def test_crosswalk_translates_only_declared_semantic_identity_fields():
    mapping = {"old/topic.md": "new/topic.md", "old/source.md": "new/source.md", "old/map.md": "new/map.md"}
    old = {"topic_path": "old/topic.md", "topic_metadata": {"type": "topic", "mocs": ["old/map.md"], "title": "old/topic.md"},
           "source_metadata": [{"path": "old/source.md", "metadata": {"type": "capture", "topics": ["old/topic.md"], "lineage_digest": "a" * 64}}],
           "authored_context": [{"section_sha256": "same"}]}
    new = crosswalk.translate_semantic_context(old, mapping, {"a" * 64: "b" * 64})
    assert new["topic_path"] == "new/topic.md"
    assert new["topic_metadata"]["title"] == "old/topic.md"
    assert new["source_metadata"][0]["metadata"]["topics"] == ["new/topic.md"]
    digest = core.input_digest([], old)
    assert crosswalk.recompute_semantic_digest([], [], old, new, digest, core, core, mapping, {"a" * 64: "b" * 64}) == core.input_digest([], new)
    with pytest.raises(crosswalk.CrosswalkError, match="lineage"):
        crosswalk.translate_semantic_context(old, mapping, {})


def test_crosswalk_self_section_and_attachment_inverse(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old_topic, new_topic = "Atlas/Notes/ai/old.md", "Atlas/Notes/ai/new.md"
    old_asset, new_asset = "Atlas/Sources/ai/old.txt", "Atlas/Sources/ai/new.txt"
    topic = "---\ntype: topic\ntitle: Agent Design\ndate: 2026-12-05\naliases: []\ntags: []\n---\n# Agent Design\n\n## Authored\n\nStable design.\n"
    for root, topic_path, asset_path in ((old, old_topic, old_asset), (new, new_topic, new_asset)):
        for path, text in ((topic_path, topic), (asset_path, "First line\nSecond line\n")):
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
    section = next(row for row in core.sections(old_topic, topic) if row["locator"].get("headings") == ["Agent Design", "Authored"])
    self_ref = core.make_source_ref(old, old_topic, section["locator"])
    attachment = core.make_source_ref(old, old_asset, {"kind": "text-lines", "start": 1, "end": 2})
    mapping = {old_topic: new_topic, old_asset: new_asset}
    pin = core.hash_bytes(b"context")
    migrated_refs = []
    for ref in (self_ref, attachment):
        migrated = crosswalk.relocate_source_ref(str(old), str(new), ref, mapping, core, core,
                                                 old_context_sha256=pin, new_context_sha256=pin)
        migrated_refs.append(migrated)
        inverse = {value: key for key, value in mapping.items()}
        restored = crosswalk.relocate_source_ref(str(new), str(old), migrated, inverse, core, core,
                                                 old_context_sha256=pin, new_context_sha256=pin)
        assert restored["path"] == ref["path"] and restored["section_sha256"] == ref["section_sha256"]
    old_refs = [self_ref, attachment]
    context = {"topic_path": old_topic, "topic_metadata": {}, "source_metadata": [], "authored_context": []}
    new_context = crosswalk.translate_semantic_context(context, mapping, {})
    digest = core.input_digest(old_refs, context)
    assert crosswalk.recompute_semantic_digest(old_refs, list(reversed(migrated_refs)), context, new_context, digest, core, core, mapping) == core.input_digest(migrated_refs, new_context)
    (new / new_asset).write_text("First line\nSecond line\nUncited extra line\n", encoding="utf-8")
    with pytest.raises(crosswalk.CrosswalkError, match="whole-file pin"):
        crosswalk.relocate_source_ref(str(old), str(new), attachment, mapping, core, core,
                                     old_context_sha256=pin, new_context_sha256=pin)


def test_snapshot_audit_reports_withheld_units_not_fresh(monkeypatch):
    ref = {"path": "old/source.md", "locator": {"kind": "whole"}, "document_id": "vault:old/source.md"}
    old_index = SimpleNamespace(resolve_snapshot=lambda *args, **kwargs: {
        "context": {"source_closure": [ref], "consumed_native_sha256": {}, "consumed_vault_context_sha256": {"k": "pin"}},
        "results": [{"source_ref": ref, "resolution": "resolved"}]})
    new_index = SimpleNamespace(_snapshot_views=lambda *args: ({}, {}, {}, set()), _locator_key=lambda locator: "locator")
    old_core = SimpleNamespace(input_digest=lambda refs: "k")
    result = crosswalk.audit_snapshot(None, "snapshot", "/old", "/new", {"old/source.md": "new/source.md"}, old_core, None, old_index, new_index)
    assert result["refs"][0]["status"] == "unavailable"
    assert result["refs"][0]["reason"] == "destination projected unit unavailable"


def test_snapshot_audit_accepts_only_proved_context_with_unchanged_section(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old_path = "Atlas/Sources/ai/old.md"
    new_path = "Atlas/Sources/ai/new.md"
    text = "---\ntype: capture\ntitle: Evidence\n---\n# Evidence\n\nUnchanged text.\n"
    for root, path in ((old, old_path), (new, new_path)):
        target = root / path
        target.parent.mkdir(parents=True)
        target.write_text(text, encoding="utf-8")
    ref = core.make_source_ref(old, old_path, {"kind": "whole"})
    old_pin, new_pin = "a" * 64, "b" * 64
    snapshot = {"context": {"source_closure": [ref], "consumed_native_sha256": {},
                            "consumed_vault_context_sha256": {core.input_digest([ref]): old_pin}},
                "results": [{"source_ref": ref, "resolution": "resolved"}]}
    old_index = SimpleNamespace(resolve_snapshot=lambda *args, **kwargs: snapshot)
    unit = {"status": "text-indexed", "details": {"projection_status": "complete", "reference_context_sha256": new_pin}}
    new_index = SimpleNamespace(_snapshot_views=lambda *args: ({}, {new_path + "#locator": unit}, {}, set()),
                                _locator_key=lambda locator: "locator", snapshot_projection_targets=lambda *args: {})
    args = (None, "snapshot", str(old), str(new), {old_path: new_path}, core, core, old_index, new_index)
    assert crosswalk.audit_snapshot(*args)["refs"][0]["status"] == "unavailable"
    assert crosswalk.audit_snapshot(*args, context_rewriter=lambda *args: True)["refs"][0]["status"] == "evidence-equal"
    (new / new_path).write_text(text.replace("Unchanged", "Altered"), encoding="utf-8")
    result = crosswalk.audit_snapshot(*args, context_rewriter=lambda *args: True)
    assert result["refs"][0]["reason"] == "cited evidence changed"


def test_snapshot_context_rewrite_uses_the_index_projection_namespace(tmp_path):
    source_path = "Atlas/Sources/ai/source.md"
    target_path = "Atlas/Notes/target.md"
    source_text = "---\ntype: capture\ntitle: Source\norigin: web\n---\n# Evidence\n\nSee [[Friendly Alias]].\n"
    for path, text in ((source_path, source_text), (target_path, "---\ntype: topic\ntitle: Friendly Alias\n---\n# Target\n")):
        absolute = tmp_path / path
        absolute.parent.mkdir(parents=True, exist_ok=True)
        absolute.write_text(text, encoding="utf-8")
    locator = next(row["locator"] for row in core.sections(source_path, source_text) if row["locator"]["kind"] == "authored-section")
    ref = core.make_source_ref(tmp_path, source_path, locator)
    _docs, units, stripped, _paths = index._snapshot_views(core, str(tmp_path), [ref])
    complete = index.snapshot_projection_targets(core, str(tmp_path), [ref])
    assert "Friendly Alias" in complete[target_path]["names"] and stripped[target_path]["names"] == []
    def pin(targets):
        rows = core.project_document(source_path, source_text, targets)["sections"]
        return next(row["reference_context_sha256"] for row in rows if row["locator"] == locator)
    stored = units[source_path + "#" + index._locator_key(locator)]["details"]["reference_context_sha256"]
    assert pin(complete) == stored
    assert pin(stripped) != stored


def test_history_binding_requires_complete_authenticated_snapshot_closure(tmp_path, monkeypatch):
    source = tmp_path / "Atlas/Sources/ai/a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: capture\ntitle: Source\n---\n# Evidence\n", encoding="utf-8")
    ref = core.make_source_ref(tmp_path, "Atlas/Sources/ai/a.md", {"kind": "whole"})
    history = "immutable revision bytes\n"
    revision_ref = {**ref, "observed_at": "2026-01-01T00:00:00Z"}
    entry = {"id": "r000001", "start": 0, "end": len(history), "metadata": {"input_digest": "d" * 64, "compiled_from": [revision_ref]}}
    snapshot = {"source_refs": [ref], "context": {"source_closure": [ref], "source_roots": [ref["document_id"]],
                "consumed_native_sha256": {}, "consumed_vault_context_sha256": {core.input_digest([ref]): "a" * 64},
                "provided": {"semantic_input_digest": "d" * 64}}}
    old_index = SimpleNamespace(IndexFailure=ValueError, recorded_snapshot_id=lambda *args: "s" * 64,
                                read_source_snapshot=lambda *args, **kwargs: snapshot)
    audit = {"snapshot_id": "s" * 64, "refs": [{"original": ref, "translated": ref, "status": "evidence-equal"}]}
    monkeypatch.setattr(crosswalk, "audit_snapshot", lambda *args: audit)
    relocated_snapshot = copy.deepcopy(snapshot)
    relocated_snapshot["context"]["provided"] = {"historic_source_snapshot_id": "s" * 64, "context": "unverified-historic"}
    new_index = SimpleNamespace(IndexFailure=ValueError, read_source_snapshot=lambda *args, **kwargs: relocated_snapshot,
                                recorded_snapshot_for_refs=lambda *args: "s" * 64,
                                _capture_roots=lambda *args: ([ref], [ref["document_id"]]),
                                _resolve_for_snapshot=lambda *args: ([{"resolution": "resolved"}], {}, snapshot["context"]["consumed_vault_context_sha256"]))
    mapping = {ref["path"]: ref["path"]}
    relocated = {"s" * 64: "a" * 64}
    with pytest.raises(crosswalk.CrosswalkError, match="missing from relocation inventory"):
        crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index)
    binding = crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index, relocated)
    assert binding["status"] == "bound" and binding["context"] == "unverified-historic" and binding["refs"] == [revision_ref]
    relocated_snapshot["context"]["provided"]["historic_source_snapshot_id"] = "b" * 64
    assert crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index, relocated)["status"] == "unavailable"
    relocated_snapshot["context"]["provided"]["historic_source_snapshot_id"] = "s" * 64
    assert core._history_binding_refs(entry, history, {"r000001": binding}) == [revision_ref]
    malformed = {**binding, "closure_pins": {**binding["closure_pins"], "source_closure": []}}
    with pytest.raises(core.KnowledgeError, match="closure is incomplete"):
        core._history_binding_refs(entry, history, {"r000001": malformed})
    missing_version = {**binding, "verifier_version": "unknown"}
    with pytest.raises(core.KnowledgeError, match="verifier version"):
        core._history_binding_refs(entry, history, {"r000001": missing_version})
    entry["metadata"]["compiled_from"] = [{**revision_ref, "published_at": "2026-01-01"}]
    mismatched = crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index, relocated)
    assert mismatched["status"] == "unavailable" and mismatched["reason"] == "translated-reference-invalid"
    entry["metadata"]["compiled_from"] = [revision_ref]
    another = {**ref, "observed_at": "2025-01-01T00:00:00Z"}
    snapshot["context"]["source_closure"] = [ref, another]
    audit["refs"].append({"original": another, "translated": another, "status": "evidence-equal"})
    ambiguous = crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index, relocated)
    assert ambiguous["status"] == "unavailable" and ambiguous["reason"] == "closure-reference-ambiguous"
    snapshot["context"]["source_closure"] = [ref]
    audit["refs"].pop()
    audit["refs"][0]["status"] = "unavailable"
    audit["refs"][0]["reason"] = "cited evidence changed"
    binding = crosswalk.bind_history_revision(entry, history, None, "/old", "/new", mapping, core, core, old_index, new_index, relocated)
    assert binding["status"] == "unavailable" and binding["reason"] == "closure-not-proved: cited evidence changed: 1"


def test_history_binding_plan_preserves_revision_bytes_and_is_idempotent(tmp_path, monkeypatch):
    old_summary = "Old summary\n"
    previous = {"date_compiled": "2026-12-04", "compiled_from": [], "summary_hash": core.hash_bytes(old_summary.encode()),
                "input_digest": core.input_digest([])}
    revision = compiler._history_entry(previous, old_summary, {"history": {"content": ""}}, core)
    metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                "date_compiled": "2026-12-05", "compiled_from": [], "summary_hash": core.hash_bytes(b"Current\n"),
                "input_digest": core.input_digest([])}
    text = "---\n" + core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision + "<!-- knowledge:history:end -->\n"
    def bind(entry, history, *args):
        return {"revision_sha256": core.hash_bytes(history[entry["start"]:entry["end"]].encode()), "status": "bound", "reason": None, "context": "unverified-historic", "refs": [],
                "relocated_snapshot_id": None, "closure_pins": {"source_closure": [], "source_roots": [], "consumed_native_sha256": {}, "consumed_vault_context_sha256": {}}, "verifier_version": "history-binding/1"}
    monkeypatch.setattr(crosswalk, "bind_history_revision", bind)
    args = (None, "/old", "/new", {}, core, core, index, index)
    plan = crosswalk.plan_history_bindings(text, text, *args)
    assert plan["unavailable_revisions"] == []
    assert core.managed_blocks(plan["content"])["history"]["content"] == revision
    repeated = crosswalk.plan_history_bindings(text, plan["content"], *args)
    assert repeated["before_sha256"] == repeated["after_sha256"]
    with pytest.raises(crosswalk.CrosswalkError, match="immutable"):
        crosswalk.plan_history_bindings(text, text.replace("Old summary", "Tampered"), *args)
    old_root, new_root = tmp_path / "old", tmp_path / "new"
    for root, path in ((old_root, "Topic/old.md"), (new_root, "Atlas/Notes/new.md")):
        note_path = root / path
        note_path.parent.mkdir(parents=True)
        note_path.write_text(text, encoding="utf-8")
    mapping = {"Topic/old.md": "Atlas/Notes/new.md"}
    planned = {"old_path": "Topic/old.md", "path": "Atlas/Notes/new.md", "before_sha256": plan["before_sha256"],
               "after_sha256": plan["after_sha256"], "content": plan["content"],
               "changes": {"history_bindings": {"unavailable_revisions": plan["unavailable_revisions"]}}}
    monkeypatch.setattr(index, "recorded_snapshot_for_refs", lambda *args: "old-id")
    modules = (core, core, index, index, {"old-id": None}, SimpleNamespace(key=str.lower), SimpleNamespace())
    assert crosswalk._verify_history_plans([planned], None, str(old_root), str(new_root), mapping, *modules)[0] == {"bound": 1}
    altered = {**planned, "changes": {"history_bindings": {"unavailable_revisions": ["r000001"]}}}
    with pytest.raises(crosswalk.CrosswalkError, match="proof mismatch"):
        crosswalk._verify_history_plans([altered], None, str(old_root), str(new_root), mapping, *modules)
    with pytest.raises(crosswalk.CrosswalkError, match="missing from manifest"):
        crosswalk._verify_history_plans([], None, str(old_root), str(new_root), mapping, *modules)


def test_compiler_apply_rechecks_bound_history_with_checked_index(tmp_path, monkeypatch):
    fixture = load("ace_bound_apply_fixture", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    checked_core, checked_index = fixture.core, fixture.index
    try:
        relative_index = "research-index/index.py"
        index_source = (ROOT / "oci-gajaeway/knowledge" / relative_index).read_bytes()
        installed_index = workspace.source_root / relative_index
        installed_index.parent.mkdir(parents=True, exist_ok=True)
        installed_index.write_bytes(index_source)
        install_path, state_path = workspace.runtime / "install.json", workspace.runtime / "state/release.json"
        install = json.loads(install_path.read_text())
        install["files"][relative_index] = checked_core.hash_bytes(index_source)
        install_path.write_text(json.dumps(install, sort_keys=True))
        state = json.loads(state_path.read_text())
        state["manifest_sha256"] = checked_core.install_manifest_sha256(install)
        state_path.write_text(json.dumps(state, sort_keys=True))
        source_path = "Atlas/Sources/ai/source.md"
        source_text = "---\ntype: capture\ntitle: Source\norigin: web\n---\n# Evidence\n\nOriginal evidence.\n"
        workspace.note(source_path, source_text)
        locator = next(row["locator"] for row in checked_core.sections(source_path, source_text) if row["locator"]["kind"] == "authored-section")
        ref = checked_core.make_source_ref(str(workspace.vault), source_path, locator)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            snapshot = checked_index.source_snapshot(workspace.connection, lease=lease, refs=[ref],
                                                       context={"semantic_input_digest": "a" * 64}, core=checked_core)
        topic_path = "Atlas/Notes/ai/Agent.md"
        metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                    "date_compiled": "2026-12-04", "compiled_from": [ref], "summary_hash": checked_core.hash_bytes(b"Old summary\n"),
                    "input_digest": "a" * 64, "history_bindings": {}}
        before = "---\n" + checked_core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nOld summary\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
        workspace.note(topic_path, before)
        with checked_core.write_lease(workspace.runtime, "compiler") as lease:
            readonly = sqlite3.connect(workspace.db_path.as_uri() + "?mode=ro", uri=True)
            context = {"index": checked_index, "connection": readonly, "lease": lease}
            after = compiler._topic_after(topic_path, before, {"current_markdown": "New summary\n"},
                                           {"source_refs": [ref], "input_digest": checked_core.input_digest([ref])}, "stale", checked_core, context)
            assert checked_core._metadata(after)["history_bindings"]["r000001"]["relocated_snapshot_id"] == snapshot["input_digest"]
            with pytest.raises(checked_core.KnowledgeError, match="compiler lease"):
                checked_core._validate_compiler_diff(topic_path, before, after)
            regions = checked_core._validate_compiler_diff(topic_path, before, after, lease)
            item = {"path": topic_path, "operation": "patch", "regions": regions,
                    "before_sha256": checked_core.hash_bytes(before.encode()), "after_sha256": checked_core.hash_bytes(after.encode()),
                    "protected_sha256": checked_core.protected_digest(topic_path, before, "compiler"), "content": after}
            manifest = {"schema": checked_core.SCHEMA, "release": lease.release, "run_id": "bound-history",
                        "root": lease.vault, "baseline": checked_core._git_head(lease.vault), "writer": "compiler", "files": [item], "moves": [], "conflicts": []}
            result = checked_core.apply_manifest(lease.vault, manifest, ".gjc/history-journal.json", ".gjc/history-receipt.json", lease)
            assert result["write_state"] == "applied"
            assert (workspace.vault / topic_path).read_text() == after
            (workspace.vault / source_path).write_text(source_text.replace("Original evidence.", "Changed evidence."))
            with pytest.raises(checked_core.KnowledgeError, match="not verified"):
                checked_core._validate_compiler_diff(topic_path, before, after, lease)
            readonly.close()
    finally:
        workspace.close()


def _synthetic_crosswalk_fixture(fixture, workspace, scratch, monkeypatch, *, overlay=False):
    """Build private, offline synthetic Git and index images under the test scratch directory."""
    checked_core, checked_index = fixture.core, fixture.index
    old_workspace = fixture.IndexWorkspace()
    old_root, new_root = old_workspace.vault, workspace.vault
    bundle = scratch / "old.bundle"
    bundle.write_bytes(base64.b64decode(SYNTHETIC_BASE_BUNDLE, validate=True))
    commit = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
    for root in (old_root, new_root):
        for command in (["git", "init", "-q", str(root)],
                        ["git", "-C", str(root), "fetch", "-q", "--no-tags", str(bundle), "refs/crosswalk/old"],
                        ["git", "-C", str(root), "checkout", "-q", "--detach", commit]):
            subprocess.run(command, env=env, capture_output=True, check=True)
    monkeypatch.setattr(checked_core, "_utc_now", lambda: "2026-12-05T00:00:00Z")
    old_topic, new_topic = "Atlas/Notes/ai/Old.md", "Atlas/Notes/ai/New.md"
    capture = "Atlas/Sources/ai/source.md"
    capture_before = "---\ntype: capture\ntitle: Source\norigin: web\ntopics:\n- Atlas/Notes/ai/Old.md\n---\n# Evidence\n\nSynthetic evidence.\n"
    old_workspace.note(capture, capture_before)
    locator = next(row["locator"] for row in checked_core.sections(capture, capture_before)
                   if row["locator"]["kind"] == "authored-section")
    ref = checked_core.make_source_ref(str(old_root), capture, locator)
    previous = {"date_compiled": "2026-12-04", "compiled_from": [ref], "summary_hash": checked_core.hash_bytes(b"First history\n"), "input_digest": "a" * 64}
    revision1 = compiler._history_entry(previous, "First history\n", {"history": {"content": ""}}, checked_core)
    previous2 = {**previous, "input_digest": "b" * 64, "summary_hash": checked_core.hash_bytes(b"Second history\n")}
    revision2 = compiler._history_entry(previous2, "Second history\n", {"history": {"content": revision1}}, checked_core)
    metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                "topics": [old_topic], "date_compiled": "2026-12-05", "compiled_from": [],
                "summary_hash": checked_core.hash_bytes(b"Current\n"), "input_digest": "c" * 64}
    topic_before = "---\n" + checked_core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision1 + revision2 + "<!-- knowledge:history:end -->\n"
    old_workspace.note(old_topic, topic_before)
    workspace.note(new_topic, topic_before)
    workspace.note(capture, capture_before)
    original_db = scratch / "original-index.db"
    try:
        with old_workspace.lease() as lease:
            old_workspace.refresh(lease)
            snapshot = checked_index.source_snapshot(old_workspace.connection, lease=lease, refs=[ref],
                                                     context={"semantic_input_digest": "a" * 64}, core=checked_core)
        with sqlite3.connect(original_db) as output:
            old_workspace.connection.backup(output)
        workspace.connection.close()
        shutil.copyfile(original_db, workspace.db_path)
        workspace.connection = sqlite3.connect(workspace.db_path)
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text())
        state["phase"] = "blocked"
        state_path.write_text(json.dumps(state, sort_keys=True))
        mapping = {old_topic: new_topic, capture: capture}
        with checked_core.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            relocated = crosswalk.materialize_historic_snapshot(workspace.connection, lease, snapshot["input_digest"],
                str(old_root), str(new_root), mapping, checked_core, checked_core, checked_index, checked_index)
            history = crosswalk.plan_history_bindings(topic_before, topic_before, workspace.connection, str(old_root), str(new_root),
                mapping, checked_core, checked_core, checked_index, checked_index, {snapshot["input_digest"]: relocated["input_digest"]})
        assert history["unavailable_revisions"] == ["r000002"]
        capture_after = checked_core.patch_frontmatter(capture_before, {"topics": [new_topic]})
        topic_after = checked_core.patch_frontmatter(history["content"], {"topics": [new_topic]})
        notes = [
            {"old_path": old_topic, "path": new_topic, "before_sha256": history["before_sha256"],
             "after_sha256": checked_core.hash_bytes(topic_after.encode()), "content": topic_after,
             "changes": {"history_bindings": {"unavailable_revisions": history["unavailable_revisions"]},
                         "typed_edges": {"topics": {"before": [old_topic], "after": [new_topic]}}}},
            {"old_path": capture, "path": capture, "before_sha256": checked_core.hash_bytes(capture_before.encode()),
             "after_sha256": checked_core.hash_bytes(capture_after.encode()), "content": capture_after,
             "changes": {"typed_edges": {"topics": {"before": [old_topic], "after": [new_topic]}}}},
        ]
        notes.sort(key=lambda item: item["path"])
        payload_json = workspace.connection.execute("SELECT payload_json FROM source_snapshots WHERE input_digest=?", (relocated["input_digest"],)).fetchone()[0]
        workspace.connection.close()
        shutil.copyfile(original_db, workspace.db_path)
        workspace.connection = sqlite3.connect(workspace.db_path)
        for root, paths, refname in ((old_root, [old_topic, capture], "old"), (new_root, [new_topic, capture], "v1")):
            subprocess.run(["git", "-C", str(root), "add", *paths], env=env, capture_output=True, check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-qm", "synthetic fixture"], env=env, capture_output=True, check=True)
            subprocess.run(["git", "-C", str(root), "update-ref", "refs/crosswalk/" + refname, "HEAD"], env=env, capture_output=True, check=True)
        old_bundle, v1_bundle = scratch / "synthetic-old.bundle", scratch / "synthetic-v1.bundle"
        subprocess.run(["git", "-C", str(old_root), "bundle", "create", str(old_bundle), "refs/crosswalk/old"], env=env, capture_output=True, check=True)
        subprocess.run(["git", "-C", str(new_root), "bundle", "create", str(v1_bundle), "refs/crosswalk/v1"], env=env, capture_output=True, check=True)
        commit = subprocess.run(["git", "-C", str(old_root), "rev-parse", "HEAD"], env=env, capture_output=True, text=True, check=True).stdout.strip()
        tree, tracked = checked_core._crosswalk_index_tree(str(new_root), env)
        for plan in notes:
            oid = subprocess.run(["git", "-C", str(new_root), "hash-object", "-w", "--stdin"], input=plan["content"].encode(), env=env, capture_output=True, check=True).stdout.decode().strip()
            subprocess.run(["git", "-C", str(new_root), "update-index", "--cacheinfo", tracked[plan["path"]][0].decode(), oid, plan["path"]], env=env, capture_output=True, check=True)
        final_tree, _ = checked_core._crosswalk_index_tree(str(new_root), env)
        subprocess.run(["git", "-C", str(new_root), "read-tree", "HEAD"], env=env, capture_output=True, check=True)
        old_overlay = [("Resource/Private.md", b"private old\n"), ("Resource/Unchanged.md", b"private bytes")] if overlay else []
        new_overlay = [("Resource/Private.md", "Atlas/Sources/ai/Private.md", b"private new\n"),
                       ("Resource/Unchanged.md", "Atlas/Sources/ai/Unchanged.md", b"private bytes")] if overlay else []
        if overlay:
            for old, new, raw in new_overlay:
                mapping[old] = new
                path = workspace.vault / new
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
        old_list = "".join(f"{checked_core.hash_bytes(raw)}  ./{path}\n" for path, raw in sorted(old_overlay)).encode()
        new_list = ("old_path\tnew_path\tsha256\n" + "".join(f"{old}\t{new}\t{checked_core.hash_bytes(raw)}\n" for old, new, raw in new_overlay)).encode()
        path_list = ("old_path\tnew_path\tkind\n" + "".join(f"{old}\t{new}\tnote\n" for old, new in sorted(mapping.items()))).encode()
        rewriter = b"def key(value):\n    return value.casefold()\ndef rewrite_links(text, *args):\n    if '[[' in text or '](' in text:\n        raise ValueError('fixture does not contain links')\n    return [text.replace('private old', 'private new')], None, None, None\ndef normalize_tags(lines):\n    return lines\ndef reseal(old, new, path):\n    return new, None\n"
        mapper = b"from pathlib import Path\nVAULT = Path('.')\ndef normalized_tags(meta):\n    return meta.get('tags', [])\n"
        payloads = {"old.bundle": old_bundle.read_bytes(), "v1.bundle": v1_bundle.read_bytes(), "old-overlay.sha256": old_list, "new-overlay.tsv": new_list,
                    "path-manifest.tsv": path_list, "original-index.db": original_db.read_bytes(), "scripts.sha256": b"",
                    "old-core.py": (ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py").read_bytes(),
                    "old-index.py": (ROOT / "oci-gajaeway/knowledge/research-index/index.py").read_bytes(),
                    "migrate.py": rewriter, "map.py": mapper}
        fields = {"old.bundle": "old_bundle_sha256", "v1.bundle": "v1_bundle_sha256", "old-overlay.sha256": "old_overlay_sha256",
                  "new-overlay.tsv": "new_overlay_sha256", "path-manifest.tsv": "path_manifest_sha256",
                  "original-index.db": "index_sha256", "scripts.sha256": "scripts_manifest_sha256",
                  "old-core.py": "old_core_sha256", "old-index.py": "old_index_sha256",
                  "migrate.py": "link_rewriter_sha256", "map.py": "path_mapper_sha256"}
        pins = {field: checked_core.hash_bytes(payloads[name]) for name, field in fields.items()}
        pins.update(old_commit=commit, new_tree=tree, final_tree=final_tree, overlay_exclusions=[])
        manifest = {"schema": "ace-crosswalk/1", "kind": "crosswalk", "verifier_version": "crosswalk-proof/1",
                    "pins": pins, "note_plans": notes, "relocated_snapshots": {snapshot["input_digest"]: relocated["input_digest"]},
                    "relocated_payload_sha256": {relocated["input_digest"]: checked_core.hash_bytes(payload_json.encode())}, "active_stale": []}
        payloads["manifest.json"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        evidence = workspace.runtime / "crosswalk-evidence"
        evidence.mkdir(mode=0o700)
        for name, raw in payloads.items():
            (evidence / name).write_bytes(raw)
            (evidence / name).chmod(0o400)
        overlay_root = evidence / "old-overlay"
        overlay_root.mkdir(mode=0o700)
        for path, raw in old_overlay:
            dest = overlay_root / path
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            for parent in dest.relative_to(overlay_root).parents:
                (overlay_root / parent).chmod(0o700)
            dest.write_bytes(raw)
            dest.chmod(0o400)
        anchor = {"release_id": "operator-cutover", "manifest_sha256": checked_core.hash_bytes(payloads["manifest.json"]), "verifier_version": "crosswalk-proof/1", "pins": pins}
        return manifest, anchor
    finally:
        old_workspace.close()


def test_crosswalk_overlay_layout_and_private_proof(tmp_path, monkeypatch):
    fixture = load("ace_overlay_layout_fixture", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    checked_core = fixture.core
    try:
        manifest, anchor = _synthetic_crosswalk_fixture(fixture, workspace, tmp_path, monkeypatch, overlay=True)
        install_path, state_path = workspace.runtime / "install.json", workspace.runtime / "state/release.json"
        install = json.loads(install_path.read_text())
        for relative in ("knowledge.py", "vault-pipeline/crosswalk.py", "vault-pipeline/compile.py",
                         "research-index/index.py", "research-index/search.py"):
            raw = (ROOT / "oci-gajaeway/knowledge" / relative).read_bytes()
            target = workspace.source_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            install["files"][relative] = checked_core.hash_bytes(raw)
        install["crosswalk"] = anchor
        state = json.loads(state_path.read_text())
        state["manifest_sha256"] = checked_core.install_manifest_sha256(install)
        install_path.write_text(json.dumps(install, sort_keys=True))
        state_path.write_text(json.dumps(state, sort_keys=True))
        overlay = workspace.vault / "Atlas/Sources/ai/Private.md"
        with checked_core.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            checked_core.require_lease(lease, workspace.vault, "migration")
            overlay.unlink()
            with pytest.raises(checked_core.KnowledgeError, match="file is unavailable"):
                checked_core.require_lease(lease, workspace.vault, "migration")
        with pytest.raises(checked_core.KnowledgeError, match="file is unavailable"):
            with checked_core.write_lease(workspace.runtime, "migration", maintenance=True):
                pass
        overlay.write_bytes(b"private new\n")
        with checked_core.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            checked_core.verify_crosswalk_manifest(lease.vault, manifest, lease)

        workspace.connection.close()
        site_runtime = workspace.project_root / ".knowledge"
        shutil.move(workspace.runtime, site_runtime)
        shutil.copytree(workspace.source_root, site_runtime / "code")
        workspace.runtime = site_runtime
        workspace.db_path = site_runtime / "data/index.db"
        workspace.connection = sqlite3.connect(workspace.db_path)
        install_path, state_path = site_runtime / "install.json", site_runtime / "state/release.json"
        install.update(source_root=str(site_runtime / "code"), db=str(workspace.db_path))
        state["manifest_sha256"] = checked_core.install_manifest_sha256(install)
        install_path.write_text(json.dumps(install, sort_keys=True))
        state_path.write_text(json.dumps(state, sort_keys=True))
        for path in (overlay, workspace.vault / "Atlas/Sources/ai/Unchanged.md"):
            path.unlink()
        with checked_core.write_lease(site_runtime, "migration", maintenance=True) as lease:
            checked_core.require_lease(lease, workspace.vault, "migration")
            checked_core.verify_crosswalk_manifest(lease.vault, manifest, lease)
            original_modules = checked_core._crosswalk_modules
            @contextlib.contextmanager
            def broken_rewriter(*args):
                with original_modules(*args) as modules:
                    modules["migrate"].rewrite_links = lambda text, *args: ([text], None, None, None)
                    yield modules
            with monkeypatch.context() as patch:
                patch.setattr(checked_core, "_crosswalk_modules", broken_rewriter)
                with pytest.raises(checked_core.KnowledgeError, match="reconstructed overlay hash mismatch"):
                    checked_core.verify_crosswalk_manifest(lease.vault, manifest, lease)
            overlay.write_bytes(b"private new\n")
            with pytest.raises(checked_core.KnowledgeError, match="present on a non-hosting clone"):
                checked_core.require_lease(lease, workspace.vault, "migration")
        with pytest.raises(checked_core.KnowledgeError, match="present on a non-hosting clone"):
            with checked_core.write_lease(site_runtime, "migration", maintenance=True):
                pass
        overlay.unlink()
        hold = site_runtime / "release-hold.json"
        hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": anchor["release_id"],
                                    "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
        hold.chmod(0o400)
        with checked_core.write_lease(site_runtime, "migration", maintenance=True, purpose="crosswalk") as lease:
            result = checked_core.crosswalk_materialize_rows(lease.vault, manifest, lease)
            assert result["state"] == "installed"
            checked_core._crosswalk_check_rows_receipt(lease, manifest)
            assert not overlay.exists()
        with monkeypatch.context() as patch:
            patch.setattr(checked_core.os.path, "realpath", lambda path: path)
            assert not checked_core._validate_runtime_layout("/workspace", "/home/ubuntu/.gajaeway/workspace/knowledge",
                                                             "/workspace/opt/knowledge", "sync", False)
    finally:
        workspace.close()


def test_crosswalk_combined_manifest_guarded_recovery(monkeypatch):
    fixture = load("ace_crosswalk_apply_fixture", ROOT / "tests/test_index_knowledge.py")
    (ROOT / ".gjc").mkdir(mode=0o700, exist_ok=True)
    scratch_manager = tempfile.TemporaryDirectory(prefix="ace-crosswalk-fixture-", dir=ROOT / ".gjc")
    scratch = Path(scratch_manager.name)
    monkeypatch.setattr(fixture, "SCRATCH", scratch / "workspace")
    workspace = fixture.IndexWorkspace()
    checked_core = fixture.core
    try:
        manifest, anchor = _synthetic_crosswalk_fixture(fixture, workspace, scratch, monkeypatch)
        install_path, state_path = workspace.runtime / "install.json", workspace.runtime / "state/release.json"
        install = json.loads(install_path.read_text())
        for relative in ("knowledge.py", "vault-pipeline/crosswalk.py", "vault-pipeline/compile.py",
                         "research-index/index.py", "research-index/search.py"):
            raw = (ROOT / "oci-gajaeway/knowledge" / relative).read_bytes()
            target = workspace.source_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            install["files"][relative] = checked_core.hash_bytes(raw)
        install["crosswalk"] = anchor
        install_path.write_text(json.dumps(install, sort_keys=True))
        state = json.loads(state_path.read_text())
        state.update(phase="blocked", manifest_sha256=checked_core.install_manifest_sha256(install))
        state_path.write_text(json.dumps(state, sort_keys=True))
        index_before = checked_core.hash_bytes(workspace.db_path.read_bytes())
        with pytest.raises(checked_core.KnowledgeError, match="migration maintenance lease"):
            checked_core.verify_crosswalk_manifest(str(workspace.vault), manifest, None)
        original_v1_tree = checked_core._crosswalk_v1_tree
        v1_calls = []
        def counted_v1(*args, **kwargs):
            v1_calls.append(1)
            return original_v1_tree(*args, **kwargs)
        monkeypatch.setattr(checked_core, "_crosswalk_v1_tree", counted_v1)
        monkeypatch.setattr(checked_core, "_crosswalk_rows_applicable", lambda *args: True)
        with checked_core.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            assert len(v1_calls) == 1
            checked_core.require_lease(lease, lease.vault, "migration")
            checked_core.require_lease(lease, lease.vault, "migration")
            assert len(v1_calls) == 1
            bad = {**manifest, "unexpected": True}
            with pytest.raises(checked_core.KnowledgeError, match="manifest bytes"):
                checked_core.verify_crosswalk_manifest(lease.vault, bad, lease)
            proof = checked_core.verify_crosswalk_manifest(lease.vault, manifest, lease)
            assert proof["history"] == {"bound": 1, "unavailable": 1}
            assert proof["typed_edges"] == 2 and proof["note_changes"] == 2 and not proof["active_stale"]
            assert not (workspace.project_root / ".gjc/crosswalk-journal.json").exists()
            with pytest.raises(checked_core.KnowledgeError, match="row receipt unavailable"):
                checked_core.apply_manifest(lease.vault, manifest, ".gjc/crosswalk-journal.json", ".gjc/crosswalk-receipt.json", lease)
            hold = workspace.runtime / "release-hold.json"
            monkeypatch.setattr(checked_core, "_lease_hold_check", lambda *args: None)
            hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": anchor["release_id"],
                                        "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
            hold.chmod(0o400)
            rows_receipt = checked_core.crosswalk_materialize_rows(lease.vault, manifest, lease)
            assert rows_receipt["state"] == "installed"
            hold.unlink()
            original_apply = checked_core._apply_journal_entry
            calls = []
            def interrupted(root, entry):
                calls.append(entry["path"])
                if len(calls) == 1:
                    original_apply(root, entry)
                    raise OSError("simulated interruption after file replacement")
                return original_apply(root, entry)
            monkeypatch.setattr(checked_core, "_apply_journal_entry", interrupted)
            result = checked_core.apply_manifest(lease.vault, manifest, ".gjc/crosswalk-journal.json", ".gjc/crosswalk-receipt.json", lease)
            assert result["write_state"] == "partial"
            interrupted_journal = json.loads((workspace.project_root / ".gjc/crosswalk-journal.json").read_text())
            assert interrupted_journal["entries"][0]["state"] == "pending"
            assert checked_core.hash_bytes((workspace.vault / interrupted_journal["entries"][0]["path"]).read_bytes()) == interrupted_journal["entries"][0]["after_sha256"]
            assert any(checked_core.hash_bytes((workspace.vault / plan["path"]).read_bytes()) == plan["before_sha256"] for plan in manifest["note_plans"])
            checked_core.require_lease(lease, lease.vault, "migration")
            monkeypatch.setattr(checked_core, "_apply_journal_entry", original_apply)
            result = checked_core.recover(lease.vault, ".gjc/crosswalk-journal.json", "resume", lease)
            assert result["write_state"] == "applied"
            assert json.loads((workspace.project_root / ".gjc/crosswalk-receipt.json").read_text()) == result
            hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": anchor["release_id"],
                                        "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
            hold.chmod(0o400)
            with pytest.raises(checked_core.KnowledgeError, match="published tree mismatch"):
                checked_core.verify_crosswalk_published(lease.vault, manifest, lease)
            subprocess.run(["git", "-C", lease.vault, "add", *[plan["path"] for plan in manifest["note_plans"]]], capture_output=True, check=True)
            subprocess.run(["git", "-C", lease.vault, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-qm", "synthetic final tree"], capture_output=True, check=True)
            published = checked_core.verify_crosswalk_published(lease.vault, manifest, lease)
            assert published["published_tree"] == manifest["pins"]["final_tree"]
            hold.unlink()
            result = checked_core.apply_manifest(lease.vault, manifest, ".gjc/crosswalk-journal.json", ".gjc/crosswalk-receipt.json", lease)
            assert result["write_state"] == "applied"
            result = checked_core.recover(lease.vault, ".gjc/crosswalk-journal.json", "rollback", lease)
            assert result["write_state"] == "rolled-back"
            assert json.loads((workspace.project_root / ".gjc/crosswalk-receipt.json.inverse.json").read_text()) == result
            assert json.loads((workspace.project_root / ".gjc/crosswalk-receipt.json").read_text())["write_state"] == "applied"
            for plan in manifest["note_plans"]:
                assert checked_core.hash_bytes((workspace.vault / plan["path"]).read_bytes()) == plan["before_sha256"]
            assert checked_core._crosswalk_check_rows_receipt(lease, manifest) == rows_receipt
        release_fixture = load("ace_crosswalk_release_fixture", ROOT / "tests/test_release_knowledge.py")
        cli = workspace.runtime / "bin/knowledge"
        cli.parent.mkdir(parents=True)
        cli.write_text(release_fixture.expected_launcher(install["python"], workspace.source_root, workspace.runtime))
        cli.chmod(0o755)
        directories = [workspace.source_root] + [path for path in workspace.source_root.rglob("*") if path.is_dir()]
        try:
            for directory in directories:
                directory.chmod(0o500)
            manifest_path = str(workspace.runtime / "crosswalk-evidence/manifest.json")
            held_args = ["crosswalk-rows", "--manifest", manifest_path]
            hold = workspace.runtime / "release-hold.json"
            hold_value = {"schema": "knowledge-release-hold/1", "release_id": anchor["release_id"],
                          "held_at": "2026-12-05T00:00:00Z", "allow": []}
            for release_id, allowed, expected_code in ((anchor["release_id"], [], 2), (install["release"], ["crosswalk"], 2),
                                                       (anchor["release_id"], ["crosswalk"], 2)):
                if hold.exists():
                    hold.chmod(0o600)
                hold_value.update(release_id=release_id, allow=allowed)
                hold.write_text(json.dumps(hold_value), encoding="utf-8")
                hold.chmod(0o400)
                held = subprocess.run([str(cli), *held_args], capture_output=True, text=True,
                                      env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, check=False)
                assert held.returncode == expected_code, held.stderr
            hold.unlink()
            apply_args = ["crosswalk-stage-tree", "--manifest", manifest_path,
                          "--journal", ".gjc/cli-journal.json", "--receipt", ".gjc/cli-receipt.json"]
            for args, expected_state in ((apply_args, "applied"),
                                         (apply_args, "applied"), (["recover", "--journal", ".gjc/cli-journal.json", "--action", "rollback"], "rolled-back")):
                result = subprocess.run([str(cli), *args], capture_output=True, text=True,
                                        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, check=False)
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout)["write_state"] == expected_state
        finally:
            for directory in directories:
                directory.chmod(0o700)
        def reanchor(value):
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            path = workspace.runtime / "crosswalk-evidence/manifest.json"
            path.chmod(0o600)
            path.write_bytes(raw)
            path.chmod(0o400)
            install["crosswalk"]["manifest_sha256"] = checked_core.hash_bytes(raw)
            install_path.write_text(json.dumps(install, sort_keys=True))
            state["manifest_sha256"] = checked_core.install_manifest_sha256(install)
            state_path.write_text(json.dumps(state, sort_keys=True))
        tampered = copy.deepcopy(manifest)
        typed = next(item for item in tampered["note_plans"] if "typed_edges" in item["changes"])
        typed["changes"]["typed_edges"]["topics"]["after"][0] = "Atlas/Notes/ai/wrong.md"
        reanchor(tampered)
        with checked_core.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            with pytest.raises(checked_core.KnowledgeError, match="crosswalk proof failed"):
                checked_core.verify_crosswalk_manifest(lease.vault, tampered, lease)
        unproved = copy.deepcopy(manifest)
        topic = next(item for item in unproved["note_plans"] if "history_bindings" in item["changes"])
        bindings = checked_core._metadata(topic["content"])["history_bindings"]
        false_binding = copy.deepcopy(bindings["r000001"])
        false_binding["revision_sha256"] = bindings["r000002"]["revision_sha256"]
        bindings["r000002"] = false_binding
        topic["content"] = checked_core.patch_frontmatter(topic["content"], {"history_bindings": bindings})
        topic["after_sha256"] = checked_core.hash_bytes(topic["content"].encode())
        topic["changes"]["history_bindings"]["unavailable_revisions"] = []
        reanchor(unproved)
        with pytest.raises(checked_core.KnowledgeError, match="final tree mismatch"):
            with checked_core.write_lease(workspace.runtime, "migration", maintenance=True):
                pass
        extra = copy.deepcopy(manifest)
        extra["note_plans"][0]["unexpected"] = True
        reanchor(extra)
        with pytest.raises(checked_core.KnowledgeError, match="manifest is invalid"):
            with checked_core.write_lease(workspace.runtime, "migration", maintenance=True):
                pass
    finally:
        workspace.close()
        scratch_manager.cleanup()


def test_synthetic_snapshot_authentication_keeps_historical_payload_immutable(tmp_path):
    source = tmp_path / "Atlas/Sources/ai/a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: capture\ntitle: Source\n---\n# Evidence\n", encoding="utf-8")
    ref = core.make_source_ref(tmp_path, "Atlas/Sources/ai/a.md", {"kind": "whole"})
    native = {"document_id": "telegram/42/7", "path": None, "locator": {"kind": "native"}, "file_sha256": None,
              "section_sha256": core.hash_bytes(b"native"), "parser": "native", "urls": [], "published_at": None, "observed_at": None}
    refs = sorted([ref, native], key=index._ref_sort_key)
    pins = {native["document_id"]: "b" * 64}
    context = {"provided": {}, "consumed_native_sha256": pins,
               "consumed_vault_context_sha256": {core.input_digest([ref]): "a" * 64},
               "source_closure": refs, "source_roots": sorted(row["document_id"] for row in refs)}
    digest = core.input_digest(refs, context)
    payload = {"input_digest": digest, "source_refs": refs, "context": context, "consumed": pins}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO metadata VALUES('schema', ?)", (index.INDEX_SCHEMA,))
    connection.execute("CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    connection.execute("INSERT INTO source_snapshots VALUES(?, ?)", (digest, encoded))
    connection.commit()
    assert index.read_source_snapshot(connection, snapshot_id=digest, core=core) == payload
    assert connection.execute("SELECT payload_json FROM source_snapshots").fetchone()[0] == encoded
    payload["context"]["consumed_vault_context_sha256"][core.input_digest([ref])] = "c" * 64
    connection.execute("UPDATE source_snapshots SET payload_json=?", (json.dumps(payload),))
    connection.commit()
    with pytest.raises(index.IndexFailure, match="corrupt"):
        index.read_source_snapshot(connection, snapshot_id=digest, core=core)


def test_historic_snapshot_verifier_checks_pins_and_current_closure(tmp_path, monkeypatch):
    source = tmp_path / "Atlas/Sources/ai/a.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: capture\ntitle: Source\n---\n# Evidence\n", encoding="utf-8")
    ref = core.make_source_ref(tmp_path, "Atlas/Sources/ai/a.md", {"kind": "whole"})
    pins = {"source_closure": [ref], "source_roots": [ref["document_id"]],
            "consumed_native_sha256": {}, "consumed_vault_context_sha256": {core.input_digest([ref]): "a" * 64}}
    context = {"provided": {}, **pins}
    identity = core.input_digest([ref], context)
    payload = {"input_digest": identity, "source_refs": [ref], "context": context, "consumed": {}}
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO metadata VALUES('schema', ?)", (index.INDEX_SCHEMA,))
    connection.execute("CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    connection.execute("INSERT INTO source_snapshots VALUES(?, ?)", (identity, json.dumps(payload, sort_keys=True, separators=(",", ":"))))
    connection.commit()
    lease = SimpleNamespace(vault=str(tmp_path), writer="compiler")
    monkeypatch.setattr(index, "_require_lease", lambda *args: (str(tmp_path), {}))
    monkeypatch.setattr(index, "_require_database", lambda *args: None)
    monkeypatch.setattr(index, "_capture_roots", lambda *args: ([ref], [ref["document_id"]]))
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(index, "resolve_snapshot", lambda *args, **kwargs: {"results": [{"source_ref": ref, "resolution": "resolved"}]})
    binding = {"status": "bound", "verifier_version": "history-binding/1", "refs": [ref],
               "relocated_snapshot_id": identity, "closure_pins": pins}
    assert index.verify_history_binding(connection, lease=lease, binding=binding, refs=[ref], core=core) is None
    previous = {"date_compiled": "2026-12-04", "compiled_from": [ref],
                "summary_hash": core.hash_bytes(b"Historic text\n"), "input_digest": "c" * 64}
    revision = compiler._history_entry(previous, "Historic text\n", {"history": {"content": ""}}, core)
    full_binding = {**binding, "revision_sha256": core.hash_bytes(revision.encode()), "reason": None, "context": "unverified-historic"}
    metadata = {"type": "topic", "title": "Agent", "compiled_from": [], "history_bindings": {"r000001": full_binding}}
    topic = "---\n" + core.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision + "<!-- knowledge:history:end -->\n"
    targets = {ref["path"]: {"names": ["Source"], "visible_anchors": []}}
    path = "Atlas/Notes/ai/Agent.md"
    static = core.project_document(path, topic, targets)
    assert "Historic text" not in "".join(section["text"] for section in static["sections"])
    context_value = {"index": index, "connection": connection, "lease": lease}
    projected = core.project_document(path, topic, targets, history_context=context_value)
    assert "Historic text" in "".join(section["text"] for section in projected["sections"])
    tampered = topic.replace(full_binding["revision_sha256"], "0" * 64)
    projected = core.project_document(path, tampered, targets, history_context=context_value)
    assert "Historic text" not in "".join(section["text"] for section in projected["sections"])
    bad = {**binding, "closure_pins": {**pins, "consumed_vault_context_sha256": {core.input_digest([ref]): "b" * 64}}}
    assert index.verify_history_binding(connection, lease=lease, binding=bad, refs=[ref], core=core) == "source-closure-unverified"
    monkeypatch.setattr(index, "_capture_roots", lambda *args: ([], []))
    assert index.verify_history_binding(connection, lease=lease, binding=binding, refs=[ref], core=core) == "source-closure-unverified"
    monkeypatch.setattr(index, "_capture_roots", lambda *args: ([ref], [ref["document_id"]]))
    monkeypatch.setattr(index, "resolve_snapshot", lambda *args, **kwargs: {"results": [{"source_ref": ref, "resolution": "excluded"}]})
    assert index.verify_history_binding(connection, lease=lease, binding=binding, refs=[ref], core=core) == "source-closure-unverified"
    index._HISTORY_VERIFICATION.active = True
    try:
        assert index.verify_history_binding(connection, lease=lease, binding=binding, refs=[ref], core=core) == "source-closure-unverified"
    finally:
        index._HISTORY_VERIFICATION.active = False
    attachment_path = "Atlas/Sources/ai/attachment.txt"
    attachment_file = tmp_path / attachment_path
    attachment_file.write_text("Cited line\nOther line\n", encoding="utf-8")
    attachment = core.make_source_ref(tmp_path, attachment_path, {"kind": "text-lines", "start": 1, "end": 1})
    attachment_pins = {"source_closure": [attachment], "source_roots": [attachment["document_id"]],
                       "consumed_native_sha256": {}, "consumed_vault_context_sha256": {core.input_digest([attachment]): "a" * 64}}
    attachment_context = {"provided": {}, **attachment_pins}
    attachment_id = core.input_digest([attachment], attachment_context)
    attachment_payload = {"input_digest": attachment_id, "source_refs": [attachment], "context": attachment_context, "consumed": {}}
    connection.execute("INSERT INTO source_snapshots VALUES(?, ?)", (attachment_id, json.dumps(attachment_payload, sort_keys=True, separators=(",", ":"))))
    connection.commit()
    monkeypatch.setattr(index, "_capture_roots", lambda *args: ([attachment], [attachment["document_id"]]))
    monkeypatch.setattr(index, "resolve_snapshot", lambda *args, **kwargs: {"results": [{"source_ref": attachment, "resolution": "resolved"}]})
    attachment_binding = {"status": "bound", "verifier_version": "history-binding/1", "refs": [attachment],
                          "relocated_snapshot_id": attachment_id, "closure_pins": attachment_pins}
    assert index.verify_history_binding(connection, lease=lease, binding=attachment_binding, refs=[attachment], core=core) is None
    attachment_file.write_text("Cited line\nChanged outside cited unit\n", encoding="utf-8")
    assert index.verify_history_binding(connection, lease=lease, binding=attachment_binding, refs=[attachment], core=core) == "source-closure-unverified"


def test_index_projects_verified_history_and_withholds_changed_source(tmp_path, monkeypatch):
    fixture = load("ace_index_workspace", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        core_module, index_module, primary = fixture.core, fixture.index, fixture.primary
        relative = "Atlas/Sources/ai/source.md"
        text = "---\ntype: capture\ntitle: Source\norigin: web\n---\n# Evidence\n\nOriginal evidence.\n"
        source = workspace.note(relative, text)
        locator = next(row["locator"] for row in core_module.sections(relative, text) if row["locator"]["kind"] == "authored-section")
        ref = core_module.make_source_ref(str(workspace.vault), relative, locator)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            kwargs = {"lease": lease, "refs": [ref], "context": {"semantic_input_digest": "a" * 64}, "core": core_module}
            snapshot = index_module.source_snapshot(workspace.connection, **kwargs)
            assert index_module.source_snapshot(workspace.connection, **kwargs)["input_digest"] == snapshot["input_digest"]
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 1
            previous = {"date_compiled": "2026-12-04", "compiled_from": [ref],
                        "summary_hash": core_module.hash_bytes(b"Historic text\n"), "input_digest": "a" * 64}
            revision = compiler._history_entry(previous, "Historic text\n", {"history": {"content": ""}}, core_module)
            names = ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")
            binding = {"revision_sha256": core_module.hash_bytes(revision.encode()), "status": "bound", "refs": [ref],
                       "reason": None, "context": "unverified-historic", "relocated_snapshot_id": snapshot["input_digest"],
                       "closure_pins": {name: snapshot["context"][name] for name in names}, "verifier_version": "history-binding/1"}
            metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                        "date_compiled": "2026-12-05", "compiled_from": [], "summary_hash": core_module.hash_bytes(b"Current\n"),
                        "input_digest": core_module.input_digest([]), "history_bindings": {"r000001": binding}}
            topic_path = "Atlas/Notes/ai/Agent.md"
            topic = "---\n" + core_module.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision + "<!-- knowledge:history:end -->\n"
            workspace.note(topic_path, topic)
            workspace.note(core_module.ACE_PATHS["home"], "---\ntype: index\ntitle: Home\n---\n# Home\n")
            workspace.refresh(lease)
            rows = workspace.connection.execute("SELECT text FROM chunks WHERE document_id=?", ("vault:" + topic_path,)).fetchall()
            assert any("Historic text" in row[0] for row in rows)
            site_notes, assets, _excluded = site._read_vault(core_module, workspace.vault)
            site_projections, _metadata = site._project_notes(core_module, site_notes, assets)
            assert "Historic text" not in "".join(section["text"] for section in site_projections[topic_path]["sections"])
            readonly = sqlite3.connect(workspace.db_path.as_uri() + "?mode=ro", uri=True)
            history_context = {"index": index_module, "connection": readonly, "lease": lease}
            notes = compiler._note_index(str(workspace.vault), core_module)
            _targets, projected, _omissions = compiler._projection_context(notes, core_module, history_context)
            assert any("Historic text" in section["text"] for section in projected[topic_path].values())
            original_targets, _states = compiler._build(str(workspace.vault), core_module, history_context=history_context)
            relocated_path = "Atlas/Sources/ai/relocated.md"
            relocated_file = workspace.note(relocated_path, text)
            workspace.refresh(lease)
            context_pin = snapshot["context"]["consumed_vault_context_sha256"][core_module.input_digest([ref])]
            moved = crosswalk.relocate_source_ref(str(workspace.vault), str(workspace.vault), ref, {relative: relocated_path},
                                                 core_module, core_module, old_context_sha256=context_pin, new_context_sha256=context_pin)
            migrated_kwargs = {**kwargs, "refs": [moved]}
            expected = {"source_closure": [moved], "source_roots": [moved["document_id"]], "consumed_native_sha256": {}}
            with pytest.raises(index_module.IndexFailure, match="expected_closure_mismatch"):
                index_module.source_snapshot(workspace.connection, **migrated_kwargs,
                                             expected_closure={**expected, "consumed_native_sha256": {"x/1": "0" * 64}})
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 1
            migrated_kwargs["expected_closure"] = expected
            migrated_snapshot = index_module.source_snapshot(workspace.connection, **migrated_kwargs)
            assert migrated_snapshot["input_digest"] != snapshot["input_digest"]
            assert index_module.source_snapshot(workspace.connection, **migrated_kwargs)["input_digest"] == migrated_snapshot["input_digest"]
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            relocated_file.unlink()
            workspace.refresh(lease)
            inverse_targets, _states = compiler._build(str(workspace.vault), core_module, history_context=history_context)
            assert {path: value["input_digest"] for path, value in original_targets.items()} == {path: value["input_digest"] for path, value in inverse_targets.items()}
            assert all(row["resolution"] == "resolved" for row in index_module.resolve_snapshot(workspace.connection, vault=str(workspace.vault), snapshot_id=snapshot["input_digest"], core=core_module)["results"])
            assert workspace.connection.execute("SELECT 1 FROM documents WHERE document_id=?", ("vault:" + relocated_path,)).fetchone() is None
            assert index_module.compilation_state(workspace.connection, {"compiled_from": [ref], "input_digest": "a" * 64, "date_compiled": "2026-12-04"}, core_module) == ("fresh", "compiled-inputs-current")
            current_meta = {**metadata, "compiled_from": [ref], "input_digest": "a" * 64,
                            "summary_hash": core_module.hash_bytes(b"Historic text\n"), "history_bindings": {}}
            current = "---\n" + core_module.yaml.safe_dump(current_meta, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nHistoric text\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n<!-- knowledge:history:end -->\n"
            answer = {"current_markdown": "New text\n"}
            target = {"source_refs": [ref], "input_digest": core_module.input_digest([ref])}
            appended = compiler._topic_after(topic_path, current, answer, target, "stale", core_module, history_context)
            appended_binding = core_module._metadata(appended)["history_bindings"]["r000001"]
            assert appended_binding["status"] == "bound" and appended_binding["relocated_snapshot_id"] == snapshot["input_digest"]
            original_payload = workspace.connection.execute("SELECT payload_json FROM source_snapshots WHERE input_digest=?", (snapshot["input_digest"],)).fetchone()[0]
            corrupt = json.loads(original_payload)
            corrupt["context"]["consumed_vault_context_sha256"][core_module.input_digest([ref])] = "f" * 64
            workspace.connection.execute("UPDATE source_snapshots SET payload_json=? WHERE input_digest=?", (json.dumps(corrupt), snapshot["input_digest"]))
            workspace.connection.commit()
            workspace.refresh(lease)
            rows = workspace.connection.execute("SELECT text FROM chunks WHERE document_id=?", ("vault:" + topic_path,)).fetchall()
            assert all("Historic text" not in row[0] for row in rows)
            workspace.connection.execute("UPDATE source_snapshots SET payload_json=? WHERE input_digest=?", (original_payload, snapshot["input_digest"]))
            workspace.connection.commit()
            workspace.refresh(lease)
            rows = workspace.connection.execute("SELECT text FROM chunks WHERE document_id=?", ("vault:" + topic_path,)).fetchall()
            assert any("Historic text" in row[0] for row in rows)
            # an unchanged corpus and snapshot set reuses the published history verdicts instead of re-projecting
            prepare_vault = index_module._prepare_vault
            def reprojected(*_args, **_kwargs):
                raise AssertionError("re-projected")
            monkeypatch.setattr(index_module, "_prepare_vault", reprojected)
            workspace.refresh(lease)
            monkeypatch.setattr(index_module, "_prepare_vault", prepare_vault)
            source.write_text(text.replace("Original evidence", "Changed evidence"), encoding="utf-8")
            workspace.refresh(lease)
            rows = workspace.connection.execute("SELECT text FROM chunks WHERE document_id=?", ("vault:" + topic_path,)).fetchall()
            assert all("Historic text" not in row[0] for row in rows)
            notes = compiler._note_index(str(workspace.vault), core_module)
            _targets, projected, _omissions = compiler._projection_context(notes, core_module, history_context)
            assert all("Historic text" not in section["text"] for section in projected[topic_path].values())
            appended = compiler._topic_after(topic_path, current, answer, target, "stale", core_module, history_context)
            assert core_module._metadata(appended)["history_bindings"]["r000001"]["status"] == "unavailable"
            readonly.close()
    finally:
        workspace.close()


def test_materialize_historic_snapshot_is_leased_and_idempotent(tmp_path, monkeypatch):
    fixture = load("ace_materialization_workspace", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        core_module, index_module = fixture.core, fixture.index
        old_path, new_path = "Atlas/Sources/ai/old.md", "Atlas/Sources/ai/new.md"
        text = "---\ntype: capture\ntitle: Source\norigin: web\n---\n# Evidence\n\nStable evidence.\n"
        workspace.note(old_path, text)
        new_file = workspace.note(new_path, text)
        locator = next(row["locator"] for row in core_module.sections(old_path, text) if row["locator"]["kind"] == "authored-section")
        ref = core_module.make_source_ref(str(workspace.vault), old_path, locator)
        old_context = {"topic_path": old_path, "topic_metadata": {}, "source_metadata": [], "authored_context": []}
        old_digest = core_module.input_digest([ref], old_context)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            original = index_module.source_snapshot(workspace.connection, lease=lease, refs=[ref], context={"semantic_input_digest": old_digest}, core=core_module)
            with pytest.raises(crosswalk.CrosswalkError, match="migration maintenance"):
                crosswalk.materialize_historic_snapshot(workspace.connection, lease, original["input_digest"], str(workspace.vault), str(workspace.vault),
                                                       {old_path: new_path}, core_module, core_module, index_module, index_module)
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["phase"] = "blocked"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        with core_module.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            args = (workspace.connection, lease, original["input_digest"], str(workspace.vault), str(workspace.vault),
                    {old_path: new_path}, core_module, core_module, index_module, index_module)
            migrated = crosswalk.materialize_historic_snapshot(*args)
            assert migrated["input_digest"] != original["input_digest"]
            assert crosswalk.materialize_historic_snapshot(*args)["input_digest"] == migrated["input_digest"]
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            new_context = crosswalk.translate_semantic_context(old_context, {old_path: new_path}, {})
            new_ref = core_module.make_source_ref(str(workspace.vault), new_path, locator)
            def build(_root, _core, contexts, history_context=None):
                is_new = history_context is not None
                path, context, source_ref = (new_path, new_context, new_ref) if is_new else (old_path, old_context, ref)
                contexts[path] = context
                return {path: {"input_digest": core_module.input_digest([source_ref], context), "source_refs": [source_ref], "omitted_refs": []}}, {path: "current-inputs"}
            checked_compiler = SimpleNamespace(_build=build)
            with pytest.raises(crosswalk.CrosswalkError, match="semantic context"):
                crosswalk.materialize_current_snapshot(*args, old_context, {"wrong": True}, old_digest, checked_compiler)
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            def stale_build(root, core, contexts, history_context=None):
                targets, states = build(root, core, contexts, history_context)
                return targets, {path: "stale" for path in states}
            with pytest.raises(crosswalk.CrosswalkError, match="compiler semantic context"):
                crosswalk.materialize_current_snapshot(*args, old_context, new_context, old_digest, SimpleNamespace(_build=stale_build))
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            current, current_digest = crosswalk.materialize_current_snapshot(*args, old_context, new_context, old_digest, checked_compiler)
            assert current_digest == core_module.input_digest(current["source_refs"], new_context)
            assert crosswalk.materialize_current_snapshot(*args, old_context, new_context, old_digest, checked_compiler)[0]["input_digest"] == current["input_digest"]
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 3
            new_file.write_text(text.replace("Stable evidence", "Changed evidence"), encoding="utf-8")
            with pytest.raises(crosswalk.CrosswalkError, match="closure is not proved"):
                crosswalk.materialize_historic_snapshot(*args)
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 3
    finally:
        workspace.close()


def test_materialize_nested_native_and_attachment_lineage(tmp_path, monkeypatch):
    fixture = load("ace_nested_materialization_workspace", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        core_module, index_module = fixture.core, fixture.index
        harness = fixture.IndexKnowledgeTests("runTest")
        binding = harness.set_x_binding(workspace, [fixture.x_post("990000000000000001", "Pinned native text")])
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["sources"] = binding
        install_path.write_text(json.dumps(install, sort_keys=True), encoding="utf-8")
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["manifest_sha256"] = fixture.canonical_digest(install)
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        native = next(row for row in fixture.primary.iter_primary_sources(binding, observed_at=fixture.OBSERVED) if row["kind"] == "observation")["source_ref"]
        old_asset, new_asset = "Atlas/Sources/ai/old.txt", "Atlas/Sources/ai/new.txt"
        workspace.note(old_asset, "Cited text\nOther text\n")
        new_file = workspace.note(new_asset, "Cited text\nOther text\n")
        locator = {"kind": "text-lines", "start": 1, "end": 2}
        old_ref = core_module.make_source_ref(str(workspace.vault), old_asset, locator)
        new_ref = core_module.make_source_ref(str(workspace.vault), new_asset, locator)
        old_capture, new_capture = "Atlas/Sources/ai/old.md", "Atlas/Sources/ai/new.md"

        def capture(attachment):
            return ("---\ntype: capture\ntitle: Capture\norigin: web\nsource_refs: "
                    + json.dumps([native, attachment], ensure_ascii=False) + "\n---\n# Evidence\n\nStable evidence.\n")

        old_text = capture(old_ref)
        workspace.note(old_capture, old_text)
        workspace.note(new_capture, capture(new_ref))
        section = next(row["locator"] for row in core_module.sections(old_capture, old_text) if row["locator"]["kind"] == "authored-section")
        ref = core_module.make_source_ref(str(workspace.vault), old_capture, section)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            original = index_module.source_snapshot(workspace.connection, lease=lease, refs=[ref], context={"semantic_input_digest": "a" * 64}, core=core_module)
        native_id = native["document_id"]
        old_pin = original["context"]["consumed_native_sha256"][native_id]
        record = json.loads(workspace.connection.execute(
            "SELECT record_json FROM native_revisions WHERE document_id=? AND normalized_sha256=?",
            (native_id, old_pin),
        ).fetchone()[0])
        record["fixture_metadata"] = "changed without changing cited text"
        new_record = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        new_pin = core_module.hash_bytes(new_record.encode("utf-8"))
        workspace.connection.execute("INSERT INTO native_revisions(document_id, normalized_sha256, record_json) VALUES(?,?,?)", (native_id, new_pin, new_record))
        workspace.connection.execute("UPDATE documents SET current_native_sha256=? WHERE document_id=?", (new_pin, native_id))
        workspace.connection.commit()
        expected = {key: original["context"][key] for key in ("source_closure", "source_roots", "consumed_native_sha256")}
        with workspace.lease() as lease:
            with pytest.raises(index_module.IndexFailure, match="expected_closure_mismatch"):
                index_module.source_snapshot(workspace.connection, lease=lease, refs=[ref], context={}, core=core_module, expected_closure=expected)
        state["phase"] = "blocked"
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        with core_module.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            args = (workspace.connection, lease, original["input_digest"], str(workspace.vault), str(workspace.vault),
                    {old_capture: new_capture, old_asset: new_asset}, core_module, core_module, index_module, index_module)
            migrated = crosswalk.materialize_historic_snapshot(*args)
            assert crosswalk.materialize_historic_snapshot(*args)["input_digest"] == migrated["input_digest"]
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            assert original["context"]["consumed_native_sha256"] == migrated["context"]["consumed_native_sha256"]
            invalid = {**expected, "consumed_native_sha256": {native_id: "0" * 64}}
            with pytest.raises(index_module.IndexFailure, match="snapshot_reference_unresolved"):
                index_module.source_snapshot(workspace.connection, lease=lease, refs=[ref], context={}, core=core_module, expected_closure=invalid)
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            assert {ref["document_id"] for ref in migrated["context"]["source_closure"]} == {"vault:" + new_capture, "vault:" + new_asset, native["document_id"]}
            assert index_module.read_source_snapshot(workspace.connection, snapshot_id=original["input_digest"], core=core_module) == original
            previous = {"date_compiled": "2026-12-04", "compiled_from": [ref], "input_digest": "a" * 64,
                        "summary_hash": core_module.hash_bytes(b"Historic text\n")}
            revision = compiler._history_entry(previous, "Historic text\n", {"history": {"content": ""}}, core_module)
            names = ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")
            history_binding = {"revision_sha256": core_module.hash_bytes(revision.encode()), "status": "bound",
                               "refs": migrated["source_refs"], "reason": None, "context": "unverified-historic",
                               "relocated_snapshot_id": migrated["input_digest"],
                               "closure_pins": {key: migrated["context"][key] for key in names}, "verifier_version": "history-binding/1"}
            metadata = {"type": "topic", "title": "Agent", "compiled_from": [], "history_bindings": {"r000001": history_binding}}
            topic = "---\n" + core_module.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision + "<!-- knowledge:history:end -->\n"
            targets = {new_capture: {"names": ["Capture"], "visible_anchors": ["Evidence"]}}
            history_context = {"index": index_module, "connection": workspace.connection, "lease": lease}
            def projected():
                return core_module.project_document("Atlas/Notes/ai/Agent.md", topic, targets, history_context=history_context)
            reason = index_module.verify_history_binding(workspace.connection, lease=lease, binding=history_binding, refs=migrated["source_refs"], core=core_module)
            assert reason is None, reason
            assert "Historic text" in "".join(section["text"] for section in projected()["sections"])
            native_row = workspace.connection.execute("SELECT * FROM documents WHERE document_id=?", (native_id,)).fetchone()
            workspace.connection.execute("DELETE FROM documents WHERE document_id=?", (native_id,))
            workspace.connection.commit()
            reason = index_module.verify_history_binding(workspace.connection, lease=lease, binding=history_binding, refs=migrated["source_refs"], core=core_module)
            assert reason == "native-unbound", reason
            withheld = projected()
            assert "Historic text" not in "".join(section["text"] for section in withheld["sections"])
            assert any(row["reason"] == "native-unbound" for row in withheld["omitted"]), withheld["omitted"]
            workspace.connection.execute("INSERT INTO documents VALUES(" + ",".join("?" for _ in native_row) + ")", tuple(native_row))
            workspace.connection.commit()
            assert "Historic text" in "".join(section["text"] for section in projected()["sections"])
            workspace.connection.execute("UPDATE documents SET current_native_sha256=? WHERE document_id=?", ("0" * 64, native_id))
            workspace.connection.commit()
            assert index_module.verify_history_binding(workspace.connection, lease=lease, binding=history_binding, refs=migrated["source_refs"], core=core_module) == "native-unbound"
            workspace.connection.execute("UPDATE documents SET current_native_sha256=? WHERE document_id=?", (new_pin, native_id))
            workspace.connection.commit()
            bad_locator = {**ref, "locator": {**ref["locator"], "headings": ["Missing"]}}
            pin = core_module.hash_bytes(b"context")
            with pytest.raises(crosswalk.CrosswalkError, match="original locator unavailable"):
                crosswalk.relocate_source_ref(str(workspace.vault), str(workspace.vault), bad_locator,
                                              {old_capture: new_capture}, core_module, core_module,
                                              old_context_sha256=pin, new_context_sha256=pin)
            new_file.write_text("Cited text\nChanged cited unit\n", encoding="utf-8")
            with pytest.raises(crosswalk.CrosswalkError, match="closure is not proved"):
                crosswalk.materialize_historic_snapshot(*args)
        (workspace.vault / new_capture).unlink()
        new_file.unlink()
        state["phase"] = "active"
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        with workspace.lease() as lease:
            workspace.refresh(lease)
            restored = index_module.resolve_snapshot(workspace.connection, vault=str(workspace.vault), snapshot_id=original["input_digest"], core=core_module)
            assert all(row["resolution"] == "resolved" for row in restored["results"])
            assert index_module.compilation_state(workspace.connection, {"compiled_from": [ref], "input_digest": "a" * 64, "date_compiled": "2026-12-04"}, core_module) == ("fresh", "compiled-inputs-current")
            assert workspace.connection.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 2
            assert workspace.connection.execute("SELECT 1 FROM documents WHERE document_id=?", ("vault:" + new_capture,)).fetchone() is None
    finally:
        workspace.close()


def test_search_history_uses_live_binding_not_old_path(tmp_path, monkeypatch):
    fixture = load("ace_search_history_workspace", ROOT / "tests/test_index_knowledge.py")
    search_module = load("ace_search_history", ROOT / "oci-gajaeway/knowledge/research-index/search.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        core_module, index_module = fixture.core, fixture.index
        harness = fixture.IndexKnowledgeTests("runTest")
        sources = harness.set_x_binding(workspace, [fixture.x_post("990000000000000002", "Native evidence")])
        install_path = workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["sources"] = sources
        install_path.write_text(json.dumps(install, sort_keys=True), encoding="utf-8")
        state_path = workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["manifest_sha256"] = fixture.canonical_digest(install)
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        native = next(row for row in fixture.primary.iter_primary_sources(sources, observed_at=fixture.OBSERVED) if row["kind"] == "observation")["source_ref"]
        old_path, new_path = "Atlas/Sources/ai/old.md", "Atlas/Sources/ai/relocated.md"
        text = "---\ntype: capture\ntitle: Capture\norigin: web\nsource_refs: " + json.dumps([native]) + "\n---\n# Evidence\n\nStable text.\n"
        old_file = workspace.note(old_path, text)
        workspace.note(new_path, text)
        locator = next(row["locator"] for row in core_module.sections(old_path, text) if row["locator"]["kind"] == "authored-section")
        original = core_module.make_source_ref(str(workspace.vault), old_path, locator)
        relocated = core_module.make_source_ref(str(workspace.vault), new_path, locator)
        with workspace.lease() as lease:
            workspace.refresh(lease)
            snapshot = index_module.source_snapshot(workspace.connection, lease=lease, refs=[relocated], context={}, core=core_module)
            previous = {"date_compiled": "2026-12-04", "compiled_from": [original], "input_digest": "a" * 64,
                        "summary_hash": core_module.hash_bytes(b"Historicneedle\n")}
            revision = compiler._history_entry(previous, "Historicneedle\n", {"history": {"content": ""}}, core_module)
            names = ("source_closure", "source_roots", "consumed_native_sha256", "consumed_vault_context_sha256")
            binding = {"revision_sha256": core_module.hash_bytes(revision.encode()), "status": "bound", "refs": [relocated],
                       "reason": None, "context": "unverified-historic", "relocated_snapshot_id": snapshot["input_digest"],
                       "closure_pins": {key: snapshot["context"][key] for key in names}, "verifier_version": "history-binding/1"}
            metadata = {"type": "topic", "title": "Agent", "date": "2026-12-05", "aliases": [], "tags": [],
                        "compiled_from": [], "date_compiled": "2026-12-05", "summary_hash": core_module.hash_bytes(b"Current\n"),
                        "input_digest": core_module.input_digest([]), "history_bindings": {"r000001": binding}}
            topic = "---\n" + core_module.yaml.safe_dump(metadata, sort_keys=False) + "---\n# Agent\n<!-- knowledge:current:start -->\nCurrent\n<!-- knowledge:current:end -->\n<!-- knowledge:history:start -->\n" + revision + "<!-- knowledge:history:end -->\n"
            old_file.unlink()
            workspace.note("Atlas/Notes/ai/Agent.md", topic)
            workspace.refresh(lease)
            actual_resolve = core_module.resolve_source_ref
            observed = []
            def resolve(root, ref, *args, **kwargs):
                observed.append(ref.get("path"))
                return actual_resolve(root, ref, *args, **kwargs)
            monkeypatch.setattr(core_module, "resolve_source_ref", resolve)
            def query():
                return search_module.search(workspace.connection, lease=lease, core=core_module, index=index_module,
                                            primary=fixture.primary, purpose="evidence", query="Historicneedle", include_history=True)["results"]
            results = query()
            assert any(row["role"] == "history" for row in results)
            assert old_path not in observed
            native_row = workspace.connection.execute("SELECT * FROM documents WHERE document_id=?", (native["document_id"],)).fetchone()
            workspace.connection.execute("DELETE FROM documents WHERE document_id=?", (native["document_id"],))
            workspace.connection.commit()
            assert workspace.connection.execute("SELECT 1 FROM chunks WHERE text LIKE '%Historicneedle%'").fetchone()
            assert query() == []
            workspace.connection.execute("INSERT INTO documents VALUES(" + ",".join("?" for _ in native_row) + ")", tuple(native_row))
            workspace.connection.commit()
            assert any(row["role"] == "history" for row in query())
            assert old_path not in observed
    finally:
        workspace.close()


def test_standalone_consumers_use_generated_paths():
    study = load("ace_test_study", ROOT / "oci-gajaeway/ops/study.py")
    assert study.ACE_CONTRACT_SHA256 == core.ACE_CONTRACT_SHA256
    assert study.STUDY_REL.as_posix() == core.ACE_PATHS["on"] + "/Rust-Quant-Crypto"

def test_index_effort_alias_source_and_symlink_refusal(tmp_path):
    aliases = tmp_path / core.ACE_PATHS["aliases"]
    assert index._read_alias_file(core, str(tmp_path)) == (None, None, {})
    aliases.parent.mkdir()
    aliases.write_text("Example:\n  aliases: [alias]\n", encoding="utf-8")
    raw, digest, values = index._read_alias_file(core, str(tmp_path))
    assert digest == core.hash_bytes(raw) and values["Example"]["aliases"] == ["alias"]
    other = tmp_path / "outside"
    other.mkdir()
    aliases.rename(other / "aliases.yaml")
    aliases.symlink_to(other / "missing.yaml")
    with pytest.raises(index.IndexFailure, match="unsafe"):
        index._read_alias_file(core, str(tmp_path))
    with pytest.raises(index.IndexFailure, match="unsafe"):
        index._alias_file_hash(core, str(tmp_path))


def test_checked_module_injection_uses_same_core_from_unrelated_cwd(tmp_path, monkeypatch):
    source_root = ROOT / "oci-gajaeway/knowledge"
    sources = {relative: (source_root / relative).read_bytes() for relative in launcher._REQUIRED_SOURCES}
    monkeypatch.setattr(launcher, "_bootstrap", lambda runtime: (str(tmp_path), str(source_root), sources))
    monkeypatch.chdir(tmp_path)
    _runtime, modules = launcher._load_checked_modules(tmp_path)
    loaded = modules["core"]
    assert loaded.ACE_CONTRACT_SHA256 == core.ACE_CONTRACT_SHA256
    assert modules["crosswalk"].__file__ == str(source_root / "vault-pipeline/crosswalk.py")
    assert callable(modules["crosswalk"].relocate_source_ref)
    aliases = tmp_path / loaded.ACE_PATHS["aliases"]
    aliases.parent.mkdir()
    aliases.write_text("Example:\n  aliases: []\n", encoding="utf-8")
    assert modules["index"]._read_alias_file(loaded, str(tmp_path))[2] == {"Example": {"aliases": []}}
    exporter = launcher._execute_checked("ace_checked_site", str(ROOT / "site/vault_export.py"), (ROOT / "site/vault_export.py").read_bytes())
    assert exporter.ACE_CONTRACT_SHA256 == loaded.ACE_CONTRACT_SHA256


def test_manifest_pair_rejects_before_any_file_validation(monkeypatch):
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_git_head", lambda root: None)
    monkeypatch.setattr(core, "_reject_legacy_daily", lambda root: None)
    lease = SimpleNamespace(release="r", vault="/vault")
    manifest = {"schema": core.SCHEMA, "release": "r", "run_id": "x", "root": "/vault", "baseline": None, "writer": "daily", "files": [{"path": "Calendar/Daily/26-12/261205.md"}], "moves": [], "conflicts": []}
    with pytest.raises(core.KnowledgeError, match="same-date"):
        core._validated_manifest_core("/vault", manifest, lease, None)


def test_crosswalk_anchor_is_installed_and_frozen_for_lease(tmp_path, monkeypatch):
    fixture = load("ace_crosswalk_anchor_workspace", ROOT / "tests/test_index_knowledge.py")
    monkeypatch.setattr(fixture, "SCRATCH", tmp_path / "workspace")
    workspace = fixture.IndexWorkspace()
    try:
        core_module = fixture.core
        monkeypatch.setattr(core_module, "_verify_crosswalk_evidence", lambda *args: None)
        pin_names = ("old_bundle_sha256", "v1_bundle_sha256", "old_overlay_sha256", "new_overlay_sha256", "index_sha256", "scripts_manifest_sha256",
                     "path_manifest_sha256", "old_core_sha256", "old_index_sha256", "link_rewriter_sha256", "path_mapper_sha256")
        pins = {name: "b" * 64 for name in pin_names}
        pins.update(old_commit="c" * 40, new_tree="d" * 40, final_tree="f" * 40,
                    overlay_exclusions=[{"path": "Atlas/Sources/private.md", "reason": "sensitive-name"}])
        anchor = {"release_id": "operator-cutover", "manifest_sha256": "a" * 64, "verifier_version": "crosswalk-proof/1", "pins": pins}
        install_path = workspace.runtime / "install.json"
        state_path = workspace.runtime / "state/release.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        state = json.loads(state_path.read_text(encoding="utf-8"))
        install["crosswalk"] = anchor
        state["phase"] = "blocked"
        state["manifest_sha256"] = core_module.install_manifest_sha256(install)
        install_path.write_text(json.dumps(install, sort_keys=True), encoding="utf-8")
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        with core_module.write_lease(workspace.runtime, "migration", maintenance=True) as lease:
            core_module.require_lease(lease, workspace.vault, "migration")
            install["crosswalk"] = {**anchor, "manifest_sha256": "e" * 64}
            state["manifest_sha256"] = core_module.install_manifest_sha256(install)
            install_path.write_text(json.dumps(install, sort_keys=True), encoding="utf-8")
            state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
            with pytest.raises(core_module.KnowledgeError, match="release/epoch changed"):
                core_module.require_lease(lease, workspace.vault, "migration")
            lease.manifest_sha256 = state["manifest_sha256"]
            with pytest.raises(core_module.KnowledgeError, match="crosswalk anchor changed"):
                core_module.require_lease(lease, workspace.vault, "migration")
        with pytest.raises(core_module.KnowledgeError, match="live write lease"):
            core_module.require_lease(lease, workspace.vault, "migration")
        with pytest.raises(core_module.KnowledgeError, match="anchor is invalid"):
            core_module._crosswalk_anchor_sha256({"crosswalk": {**anchor, "extra": True}})
        with pytest.raises(core_module.KnowledgeError, match="pins are invalid"):
            core_module._crosswalk_anchor_sha256({"crosswalk": {**anchor, "pins": {**pins, "index_sha256": "bad"}}})
        with pytest.raises(core_module.KnowledgeError, match="exclusions are invalid"):
            core_module._crosswalk_anchor_sha256({"crosswalk": {**anchor, "pins": {**pins, "overlay_exclusions": pins["overlay_exclusions"] * 2}}})
        assert core_module._crosswalk_anchor_sha256({}) is None
    finally:
        workspace.close()


def test_crosswalk_candidate_ignored_tool_state_only(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    (vault / ".gitignore").write_text(
        ".claude/\n.DS_Store\n__pycache__/\ndocs/\nlocal/\nignored.md\n", encoding="utf-8"
    )
    for relative in (".claude/settings.md", "Atlas/Notes/.DS_Store", "Atlas/Notes/__pycache__/cache.pyc",
                     "docs/tool.bin", "local/tool.bin", "Atlas/Notes/pinned.md"):
        path = vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    allowed = {".gitignore", "Atlas/Notes/pinned.md"}
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    core._verify_crosswalk_candidate(str(vault), allowed, env)

    for relative in ("docs/handoff.md", "local/API.md", "Atlas/Notes/__pycache__/note.md"):
        path = vault / relative
        path.write_text("indexable", encoding="utf-8")
        with pytest.raises(core.KnowledgeError, match="unpinned file"):
            core._verify_crosswalk_candidate(str(vault), allowed, env)
        path.unlink()

    for relative in ("Atlas/Notes/x.md", "Atlas/Notes/ignored.md", "Atlas/Notes/unexpected.bin"):
        path = vault / relative
        path.write_text("unexpected", encoding="utf-8")
        with pytest.raises(core.KnowledgeError, match="unpinned file"):
            core._verify_crosswalk_candidate(str(vault), allowed, env)
        path.unlink()

    (vault / ".gitignore").write_text("", encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="unpinned"):
        core._verify_crosswalk_candidate(str(vault), allowed, env)


def test_crosswalk_evidence_checks_bytes_membership_and_bundle(tmp_path, monkeypatch):
    runtime, vault = tmp_path / "runtime", tmp_path / "vault"
    evidence = runtime / "crosswalk-evidence"
    (evidence / "old-overlay/Resource/AI").mkdir(parents=True, mode=0o700)
    for path in (runtime, evidence, evidence / "old-overlay", evidence / "old-overlay/Resource", evidence / "old-overlay/Resource/AI"):
        path.chmod(0o700)
    new_path = vault / "Atlas/Sources/ai/new.md"
    new_path.parent.mkdir(parents=True)
    new_path.write_bytes(b"new evidence")
    old_bytes = b"old evidence"
    old_path = evidence / "old-overlay/Resource/AI/old.md"
    old_path.write_bytes(old_bytes)
    old_path.chmod(0o400)
    payloads = {
        "old.bundle": b"fixture bundle", "v1.bundle": b"fixture v1 bundle",
        "old-overlay.sha256": (core.hash_bytes(old_bytes) + "  ./Resource/AI/old.md\n").encode(),
        "new-overlay.tsv": ("old_path\tnew_path\tsha256\nResource/AI/old.md\tAtlas/Sources/ai/new.md\t" + core.hash_bytes(b"new evidence") + "\n").encode(),
        "path-manifest.tsv": b"old_path\tnew_path\nResource/AI/old.md\tAtlas/Sources/ai/new.md\n",
        "original-index.db": b"fixture index", "scripts.sha256": b"fixture scripts",
        "old-core.py": b"old core", "old-index.py": b"old index", "migrate.py": b"rewriter", "map.py": b"mapper",
    }
    fields = {"old.bundle": "old_bundle_sha256", "v1.bundle": "v1_bundle_sha256", "old-overlay.sha256": "old_overlay_sha256",
              "new-overlay.tsv": "new_overlay_sha256", "path-manifest.tsv": "path_manifest_sha256",
              "original-index.db": "index_sha256", "scripts.sha256": "scripts_manifest_sha256",
              "old-core.py": "old_core_sha256", "old-index.py": "old_index_sha256",
              "migrate.py": "link_rewriter_sha256", "map.py": "path_mapper_sha256"}
    pins = {field: core.hash_bytes(payloads[name]) for name, field in fields.items()}
    pins.update(old_commit="c" * 40, new_tree=core.hashlib.sha1(b"tree 0\0").hexdigest(), final_tree=core.hashlib.sha1(b"tree 0\0").hexdigest(), overlay_exclusions=[])
    manifest = {"schema": "ace-crosswalk/1", "kind": "crosswalk", "verifier_version": "crosswalk-proof/1",
                "pins": pins, "note_plans": [], "relocated_snapshots": {}, "relocated_payload_sha256": {}, "active_stale": []}
    payloads["manifest.json"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    for name, data in payloads.items():
        (evidence / name).write_bytes(data)
        (evidence / name).chmod(0o400)
    anchor = {"release_id": "operator-cutover", "manifest_sha256": core.hash_bytes(payloads["manifest.json"]), "verifier_version": "crosswalk-proof/1", "pins": pins}
    def git(argv, **kwargs):
        output = ("c" * 40 + " refs/crosswalk/old\n" if "list-heads" in argv else
                  b"Atlas/Sources/ai/new.md\0" if "check-ignore" in argv else b"")
        return SimpleNamespace(returncode=0, stdout=output)
    monkeypatch.setattr(core.subprocess, "run", git)
    monkeypatch.setattr(core, "_crosswalk_v1_tree", lambda *args: (core._crosswalk_index_tree(str(vault), {})[1], {}, ""))
    verify_evidence = core._verify_crosswalk_evidence
    monkeypatch.setattr(core, "_verify_crosswalk_evidence", lambda runtime, vault, anchor: verify_evidence(runtime, vault, anchor, True))
    core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    with pytest.raises(core.KnowledgeError, match="present on a non-hosting clone"):
        verify_evidence(str(runtime), str(vault), anchor, False)
    new_path.unlink()
    with pytest.raises(core.KnowledgeError, match="file is unavailable"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    new_path.parent.rmdir()
    new_path.parent.parent.rmdir()
    new_path.parent.parent.parent.rmdir()
    verify_evidence(str(runtime), str(vault), anchor, False)
    old_clone_path = vault / "Resource/AI/old.md"
    old_clone_path.parent.mkdir(parents=True)
    old_clone_path.write_bytes(old_bytes)
    with pytest.raises(core.KnowledgeError, match="present on a non-hosting clone"):
        verify_evidence(str(runtime), str(vault), anchor, False)
    old_clone_path.unlink()
    old_clone_path.symlink_to("missing")
    with pytest.raises(core.KnowledgeError, match="present on a non-hosting clone"):
        verify_evidence(str(runtime), str(vault), anchor, False)
    old_clone_path.unlink()
    old_clone_path.parent.rmdir()
    old_clone_path.parent.parent.rmdir()
    new_path.parent.mkdir(parents=True)
    new_path.write_bytes(b"new evidence")
    bad = evidence / "old-core.py"
    bad.chmod(0o600)
    bad.write_bytes(b"tampered")
    bad.chmod(0o400)
    with pytest.raises(core.KnowledgeError, match="hash mismatch"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    bad.chmod(0o600)
    bad.write_bytes(payloads["old-core.py"])
    bad.chmod(0o400)
    extra = evidence / "extra"
    extra.write_bytes(b"unexpected")
    with pytest.raises(core.KnowledgeError, match="membership mismatch"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    extra.unlink()
    new_path.write_bytes(b"changed")
    with pytest.raises(core.KnowledgeError, match="hash mismatch"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    new_path.write_bytes(b"new evidence")
    overlay_manifest = {**manifest, "note_plans": [{
        "old_path": "Resource/AI/old.md", "path": "Atlas/Sources/ai/new.md",
        "before_sha256": core.hash_bytes(b"new evidence"), "after_sha256": core.hash_bytes(b"updated"),
        "content": "updated", "changes": {"typed_edges": {"topics": {"before": ["Resource/AI/old.md"], "after": ["Atlas/Sources/ai/new.md"]}}},
    }]}
    encoded = json.dumps(overlay_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (evidence / "manifest.json").chmod(0o600)
    (evidence / "manifest.json").write_bytes(encoded)
    (evidence / "manifest.json").chmod(0o400)
    overlay_anchor = {**anchor, "manifest_sha256": core.hash_bytes(encoded)}
    with pytest.raises(core.KnowledgeError, match="hash mismatch"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    with pytest.raises(core.KnowledgeError, match="untracked overlay"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), overlay_anchor)
    new_path.write_bytes(b"new evidence")
    (evidence / "manifest.json").chmod(0o600)
    (evidence / "manifest.json").write_bytes(payloads["manifest.json"])
    (evidence / "manifest.json").chmod(0o400)
    extra_candidate = vault / "unexpected.md"
    extra_candidate.write_bytes(b"unexpected")
    with pytest.raises(core.KnowledgeError, match="unpinned file"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    extra_candidate.unlink()
    extra_directory = vault / "unexpected"
    extra_directory.mkdir()
    with pytest.raises(core.KnowledgeError, match="unpinned directory"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    extra_directory.rmdir()
    def wrong_tree(argv, **kwargs):
        if "list-heads" in argv:
            output = "c" * 40 + " refs/crosswalk/old\n"
        elif "ls-files" in argv:
            output = b"100644 " + b"a" * 40 + b" 0\twrong.md\0"
        else:
            output = b""
        return SimpleNamespace(returncode=0, stdout=output)
    monkeypatch.setattr(core.subprocess, "run", wrong_tree)
    with pytest.raises(core.KnowledgeError, match="candidate tree changed"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    def wrong_head(argv, **kwargs):
        output = "c" * 40 + " refs/crosswalk/wrong\n" if "list-heads" in argv else b""
        return SimpleNamespace(returncode=0, stdout=output)
    monkeypatch.setattr(core.subprocess, "run", wrong_head)
    with pytest.raises(core.KnowledgeError, match="bundle is invalid"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    tracked = vault / "tracked.md"
    tracked.write_bytes(b"old text")
    oid = core.hashlib.sha1(b"blob 8\0old text").hexdigest()
    tree_entry = b"100644 tracked.md\0" + bytes.fromhex(oid)
    tree_id = core.hashlib.sha1(b"tree " + str(len(tree_entry)).encode() + b"\0" + tree_entry).hexdigest()
    pins = {**pins, "new_tree": tree_id}
    manifest = {**manifest, "pins": pins, "note_plans": [{"old_path": "old.md", "path": "tracked.md", "before_sha256": core.hash_bytes(b"old text"),
                                                            "after_sha256": core.hash_bytes(b"new text"), "content": "new text",
                                                            "changes": {"typed_edges": {"topics": {"before": ["old.md"], "after": ["tracked.md"]}}}}]}
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (evidence / "manifest.json").chmod(0o600)
    (evidence / "manifest.json").write_bytes(encoded)
    (evidence / "manifest.json").chmod(0o400)
    anchor = {**anchor, "manifest_sha256": core.hash_bytes(encoded), "pins": pins}
    def tracked_git(argv, **kwargs):
        if "list-heads" in argv:
            output = "c" * 40 + " refs/crosswalk/old\n"
        elif "ls-files" in argv:
            output = b"100644 " + oid.encode() + b" 0\ttracked.md\0"
        else:
            output = b""
        return SimpleNamespace(returncode=0, stdout=output)
    monkeypatch.setattr(core.subprocess, "run", tracked_git)
    core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    manifest["note_plans"][0]["unexpected"] = True
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (evidence / "manifest.json").chmod(0o600)
    (evidence / "manifest.json").write_bytes(encoded)
    (evidence / "manifest.json").chmod(0o400)
    with pytest.raises(core.KnowledgeError, match="manifest is invalid"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), {**anchor, "manifest_sha256": core.hash_bytes(encoded)})
    del manifest["note_plans"][0]["unexpected"]
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (evidence / "manifest.json").chmod(0o600)
    (evidence / "manifest.json").write_bytes(encoded)
    (evidence / "manifest.json").chmod(0o400)
    tracked.write_bytes(b"new text")
    core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)
    tracked.write_bytes(b"third")
    with pytest.raises(core.KnowledgeError, match="candidate file changed"):
        core._verify_crosswalk_evidence(str(runtime), str(vault), anchor)


def test_full_daily_manifest_preflight(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_git_head", lambda root: None)
    root = str(tmp_path.resolve())
    lease = SimpleNamespace(release="r", vault=root)
    def entry(path, content, regions):
        return {"path": path, "operation": "create", "regions": regions,
                "before_sha256": None, "after_sha256": core.hash_bytes(content.encode()),
                "protected_sha256": None, "content": content}
    files = [entry("Calendar/Daily/26-12/261205.md", note(), ["daily:init"]),
             entry("Calendar/Logs/261205.md", "<!-- daily:log:261205 -->\ndetails\n", ["daily:log"])]
    manifest = {"schema": core.SCHEMA, "release": "r", "run_id": "x", "root": root,
                "baseline": None, "writer": "daily", "files": files, "moves": [], "conflicts": []}
    normalized, moves, _digest = core._validated_manifest_core(root, manifest, lease, None)
    assert len(normalized) == 2 and not moves
    files[1]["content"] = "<!-- daily:log:261204 -->\ndetails\n"
    files[1]["after_sha256"] = core.hash_bytes(files[1]["content"].encode())
    with pytest.raises(core.KnowledgeError, match="marker"):
        core._validated_manifest_core(root, manifest, lease, None)


def test_recovery_receipt_reports_pair_only_after_hash_verification(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "_require_write_capable", lambda *args: None)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    monkeypatch.setattr(core, "_scratch_path", lambda lease, path: str(path))
    monkeypatch.setattr(core, "_reject_legacy_daily", lambda root: None)
    writes = []
    monkeypatch.setattr(core, "_write_json_atomic", lambda path, value: writes.append((path, copy.deepcopy(value))))
    root = str(tmp_path.resolve())
    lease = SimpleNamespace(vault=root, project_root=root, writer="daily", release="r", epoch="e")
    manifest = {"writer": "daily", "run_id": "x", "root": root}
    digest = core.hash_bytes(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    paths = ["Calendar/Daily/26-12/261205.md", "Calendar/Logs/261205.md"]
    entries = []
    for path in paths:
        absolute = tmp_path / path
        absolute.parent.mkdir(parents=True, exist_ok=True)
        absolute.write_text("after", encoding="utf-8")
        entries.append({"path": path, "operation": "patch", "before_sha256": core.hash_bytes(b"before"), "after_sha256": core.hash_bytes(b"after")})
    doc = {"schema": core.SCHEMA, "root": root, "project_root": root, "manifest": manifest,
           "manifest_sha256": digest, "writer": "daily", "run_id": "x", "release": "r", "epoch": "e", "entries": entries, "receipt_path": "receipt"}
    monkeypatch.setattr(core, "_read_json", lambda path: doc)
    monkeypatch.setattr(core, "_validated_recovery_manifest", lambda *args: (entries, [], digest))
    receipt = core.recover(root, "journal", "resume", lease)
    assert receipt["write_state"] == "applied"
    assert receipt["epoch"] == lease.epoch
    assert [(path, item["write_state"]) for path, item in writes if path == "receipt"] == [("receipt", "partial"), ("receipt", "applied")]
    assert {row["path"] for row in receipt["files"]} == set(paths)
    monkeypatch.setattr(core, "_entry_state", lambda root, entry: "after")
    monkeypatch.setattr(core, "_rollback_journal_entry", lambda root, entry: (tmp_path / entry["path"]).write_text("before", encoding="utf-8"))
    receipt = core.recover(root, "journal", "rollback", lease)
    assert receipt["write_state"] == "rolled-back" and receipt["files"] == []
    assert [(path, item["write_state"]) for path, item in writes if path == "receipt"][-2:] == [("receipt", "partial"), ("receipt", "rolled-back")]


def test_daily_import_receipt_requires_frozen_precutover_source(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_Lease", SimpleNamespace)
    monkeypatch.setattr(core, "require_lease", lambda lease, root, writer: None if writer == lease.writer else (_ for _ in ()).throw(core.KnowledgeError("writer mismatch")))
    root = str(tmp_path.resolve())
    stage = tmp_path / "evidence/vault-ace/stage"
    vault = stage / "vault-v1"
    original = stage / "vault/Daily/26-12/261204.md"
    vault.mkdir(parents=True)
    original.parent.mkdir(parents=True)
    original.write_text("frozen", encoding="utf-8")
    # a re-pinned source: the receipt must take the approved source commit from the anchor, never a constant
    source_commit = "32370266" + "0" * 32
    monkeypatch.setattr(core, "_git_head", lambda root: source_commit if str(root) == str(stage / "vault") else "55c4db6bc53d0a01edeacd3373b64456403025c9")
    monkeypatch.setattr(core, "_daily_target_commit", lambda lease: "55c4db6bc53d0a01edeacd3373b64456403025c9")
    monkeypatch.setattr(core, "_daily_source_commit", lambda lease: source_commit)
    monkeypatch.setattr(core, "_daily_import_blob_hash", lambda *args: core.hash_bytes(b"frozen"))
    lease = SimpleNamespace(vault=str(vault), project_root=root, writer="migration", release="r", epoch="e", maintenance=False)
    imports = vault / ".gjc/evidence/daily-import"
    source = imports / "sources/source.note"
    source.parent.mkdir(parents=True)
    source.write_text("frozen", encoding="utf-8")
    source.chmod(0o600)
    row = {"date": "261204", "source_path": source.relative_to(imports).as_posix(),
           "original_path": "Daily/26-12/261204.md", "source_sha256": core.hash_bytes(b"frozen"),
           "revision_sha256": core.hash_bytes(b"revision"), "exceptions": []}
    revision = imports / "revisions" / (row["revision_sha256"] + ".json")
    revision.parent.mkdir()
    revision.write_bytes(b"revision")
    revision.chmod(0o600)
    ledger = {"schema": "daily-import-ledger/1", "source_root": str(stage / "vault"),
              "source_commit": source_commit, "target_root": str(vault),
              "target_commit": "55c4db6bc53d0a01edeacd3373b64456403025c9", "cutover_date": "261205", "cutover_partial": None, "days": [row], "missing_dates": ["261203"]}
    path = imports / "ledger.json"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    path.chmod(0o600)
    receipt = core.issue_daily_import_receipt(path, "261204", lease)
    assert receipt["kind"] == "daily-import" and "write_state" not in receipt
    assert receipt["source_sha256"] == row["source_sha256"]
    issued = vault / ".gjc/evidence/daily-records/import-receipts" / receipt["ledger_sha256"] / "261204.json"
    assert core.verify_daily_import_receipt(path, "261204", issued, vault) == receipt
    forged = imports / "forged.json"
    forged.write_text('{}', encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="authoritative"):
        core.verify_daily_import_receipt(path, "261204", forged, vault)
    row["original_path"] = "Daily/26-12/261203.md"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="original path does not match date"):
        core.issue_daily_import_receipt(path, "261204", lease)
    row["original_path"] = "Daily/26-12/261204.md"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.setattr(core, "_daily_import_blob_hash", lambda *args: core.hash_bytes(b"different"))
    with pytest.raises(core.KnowledgeError, match="original source hash mismatch"):
        core.issue_daily_import_receipt(path, "261204", lease)
    monkeypatch.setattr(core, "_daily_import_blob_hash", lambda *args: core.hash_bytes(b"frozen"))
    ledger["days"].append(row)
    path.write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="duplicate"):
        core.issue_daily_import_receipt(path, "261204", lease)
    ledger["days"].pop()
    path.write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="precede cutover"):
        core.issue_daily_import_receipt(path, "261205", lease)
    ledger["source_commit"] = "45b512795fd05baa1485c3a4cd615857abf4a896"
    path.write_text(json.dumps(ledger), encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="ledger binding mismatch"):
        core.issue_daily_import_receipt(path, "261204", lease)
    ledger["source_commit"] = source_commit
    path.write_text(json.dumps(ledger), encoding="utf-8")
    revision.write_bytes(b"changed")
    with pytest.raises(core.KnowledgeError, match="revision hash mismatch"):
        core.issue_daily_import_receipt(path, "261204", lease)
    revision.write_bytes(b"revision")
    source.write_text("changed", encoding="utf-8")
    with pytest.raises(core.KnowledgeError, match="hash mismatch"):
        core.issue_daily_import_receipt(path, "261204", lease)


def test_staged_import_runtime_only_allows_receipt_lease(tmp_path):
    root = str(tmp_path.resolve())
    source = str(tmp_path / "oci-gajaeway/knowledge")
    runtime = str(tmp_path / "evidence/vault-ace/stage/daily-import/runtime")
    core._validate_runtime_layout(root, source, runtime, "migration", True)
    with pytest.raises(core.KnowledgeError, match="migration maintenance"):
        core._validate_runtime_layout(root, source, runtime, "capture", False)
    lease = core._Lease(runtime, "migration", True, root, source, "vault", "db", "null", "r", "e", "a", 0, "lock", 0, 0, "token")
    with pytest.raises(core.KnowledgeError, match="cannot write vault files"):
        core._require_write_capable(lease)


def test_second_file_failure_never_emits_applied_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_require_write_capable", lambda *args: None)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    root = str(tmp_path.resolve())
    lease = SimpleNamespace(vault=root, project_root=root, writer="daily", release="r", epoch="e")
    paths = ["Calendar/Daily/26-12/261205.md", "Calendar/Logs/261205.md"]
    files = [{"path": path, "operation": "create", "before_sha256": None, "after_sha256": core.hash_bytes(b"created"),
              "before_content": None, "content": b"created", "regions": []} for path in paths]
    manifest = {"writer": "daily", "run_id": "x"}
    monkeypatch.setattr(core, "_validated_manifest", lambda *args: (files, [], "d" * 64))
    monkeypatch.setattr(core, "_state_paths", lambda *args: ("journal", "receipt"))
    monkeypatch.setattr(core, "_write_json_atomic", lambda *args: None)
    def apply(root, entry):
        if entry["path"] == paths[1]:
            raise core.KnowledgeError("second write failed")
        path = tmp_path / entry["path"]
        path.parent.mkdir(parents=True)
        path.write_bytes(b"created")
    monkeypatch.setattr(core, "_apply_journal_entry", apply)
    result = core.apply_manifest(root, manifest, "journal", "receipt", lease)
    assert result["write_state"] == "partial"
    assert not (tmp_path / paths[1]).exists()


def test_noop_apply_receipt_binds_actual_epoch_across_release_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_require_write_capable", lambda *args: None)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    root = str(tmp_path.resolve())
    target = tmp_path / "day.md"
    target.write_bytes(b"same")
    digest = core.hash_bytes(b"same")
    files = [{"path": "day.md", "operation": "noop", "before_sha256": digest,
              "after_sha256": digest, "before_content": b"same", "content": b"same", "regions": []}]
    manifest = {"writer": "daily", "run_id": "same-run"}
    monkeypatch.setattr(core, "_validated_manifest", lambda *args: (files, [], "d" * 64))
    monkeypatch.setattr(core, "_state_paths", lambda *args: (str(tmp_path / "journal"), str(tmp_path / "receipt")))
    lease = SimpleNamespace(vault=root, project_root=root, writer="daily", release="A", epoch=1)
    first = core.apply_manifest(root, manifest, "journal", "receipt", lease)
    lease.release, lease.epoch = "B", 2
    second = core.apply_manifest(root, manifest, "journal", "receipt", lease)
    lease.release, lease.epoch = "A", 3
    third = core.apply_manifest(root, manifest, "journal", "receipt", lease)
    assert (first["release"], first["epoch"]) == ("A", 1)
    assert (second["release"], second["epoch"]) == ("B", 2)
    assert (third["release"], third["epoch"]) == ("A", 3)
    assert first != third and not (tmp_path / "journal").exists()
    assert json.loads((tmp_path / "receipt").read_text()) == third


def test_all_file_verification_rejects_first_file_changed_during_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_require_write_capable", lambda *args: None)
    monkeypatch.setattr(core, "require_lease", lambda *args: None)
    root = str(tmp_path.resolve())
    lease = SimpleNamespace(vault=root, project_root=root, writer="daily", release="r", epoch="e")
    paths = ["Calendar/Daily/26-12/261205.md", "Calendar/Logs/261205.md"]
    files = [{"path": path, "operation": "create", "before_sha256": None, "after_sha256": core.hash_bytes(b"created"),
              "before_content": None, "content": b"created", "regions": []} for path in paths]
    manifest = {"writer": "daily", "run_id": "x"}
    monkeypatch.setattr(core, "_validated_manifest", lambda *args: (files, [], "d" * 64))
    monkeypatch.setattr(core, "_state_paths", lambda *args: ("journal", "receipt"))
    monkeypatch.setattr(core, "_write_json_atomic", lambda *args: None)
    def apply(root, entry):
        path = tmp_path / entry["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"created")
        if entry["path"] == paths[1]:
            (tmp_path / paths[0]).write_bytes(b"changed")
    monkeypatch.setattr(core, "_apply_journal_entry", apply)
    result = core.apply_manifest(root, manifest, "journal", "receipt", lease)
    assert result["write_state"] == "partial"
    assert "after hash mismatch" in result["conflicts"][0]["reason"]


def test_daily_source_commit_comes_from_the_installed_anchor(monkeypatch):
    lease = types.SimpleNamespace(vault="/v", runtime="/r")
    monkeypatch.setattr(core, "require_lease", lambda *a: None)
    monkeypatch.setattr(core, "_require_crosswalk_hold", lambda l: None)
    monkeypatch.setattr(core, "_runtime_documents",
                        lambda runtime: ({"crosswalk": {"pins": {"old_commit": "c" * 40}}}, {}))
    assert core._daily_source_commit(lease) == "c" * 40
    monkeypatch.setattr(core, "_runtime_documents", lambda runtime: ({}, {}))
    with pytest.raises(core.KnowledgeError):
        core._daily_source_commit(lease)
