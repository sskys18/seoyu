import importlib.util
import tempfile
import os
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_PROFILE = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump({'oci_ssh_target': 'ubuntu@oci.example', 'oci_ssh_key': '/keys/oci.example'}, _PROFILE)
_PROFILE.close()
os.environ["SEOYU_PROFILE"] = _PROFILE.name
spec = importlib.util.spec_from_file_location("sb_send", ROOT / "mac/ops/sb-send.py")
sb_send = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb_send)

GEN_A = "a" * 32
GEN_B = "b" * 32


class FakeRemote:
    """Scripted OCI side: records calls and answers stage/activate/ack."""

    def __init__(self, gen=GEN_A, commit=True, lose_activate_reply=False):
        self.calls, self.gen, self.commit, self.lose = [], gen, commit, lose_activate_reply
        self.committed, self.pending, self.archive = None, None, None
        self.phase, self.authorized = "idle", []
        self.builder, self.builders, self.serving = "builder-1", {}, True
        self.held = ""

    def run(self, args, stdin=None):
        if args[0] == "hold":
            return self.held  # admission probe; not part of the publish protocol sequence
        self.calls.append(args[0])
        if args[0] == "stage":
            self.archive, self.pending = stdin, self.gen
            self.builders[self.gen] = self.builder
            return self.gen
        if args[0] == "activate":
            if self.commit:
                self.committed, self.pending = self.pending, None
                self.phase = "committed"
                self.authorized.append(self.committed)
            if self.lose:
                self.lose = False
                raise OSError("ssh reply lost")
            return ""
        if args[0] == "ack":
            gen = args[1]
            return "ok" if gen == self.committed else "pending" if gen == self.pending else "unknown"
        if args[0] == "status":
            return json.dumps({"phase": self.phase, "committed": self.committed, "authorized": self.authorized,
                               "builder": self.builder, "builders": self.builders, "serving": self.serving})
        raise AssertionError(args)


def content(tmp_path):
    src = tmp_path / "content"
    (src / "n").mkdir(parents=True, exist_ok=True)
    (src / "index.md").write_text("---\ntitle: Home\nsecret: CANARY\n---\n[[n/a]]\n", encoding="utf-8")
    (src / "n/a.md").write_text("a\n", encoding="utf-8")
    return src


def test_publish_sends_clean_archive_and_records_after_commit(tmp_path):
    remote, state = FakeRemote(), tmp_path / "state"
    assert sb_send.publish(content(tmp_path), state, remote) == GEN_A
    assert remote.calls == ["stage", "activate", "ack"]
    names = tarfile.open(fileobj=io.BytesIO(remote.archive)).getnames()
    assert {"space", "web", "manifest.json", "redirects.map.conf", "space/index.md", "space/n/a.md"} <= set(names)
    assert not any(Path(n).name.startswith("._") for n in names)
    home = tarfile.open(fileobj=io.BytesIO(remote.archive)).extractfile("space/index.md").read().decode()
    assert "CANARY" not in home
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_A
    assert not (state / "sb-inflight.json").exists()


def test_uncommitted_activation_keeps_inflight_and_no_record(tmp_path):
    remote, state = FakeRemote(commit=False), tmp_path / "state"
    with pytest.raises(ValueError, match="did not commit"):
        sb_send.publish(content(tmp_path), state, remote)
    assert not (state / "sb-last-published.json").exists()
    assert json.loads((state / "sb-inflight.json").read_text())["generation"] == GEN_A


def test_lost_reply_after_remote_commit_is_reconciled_as_ok(tmp_path):
    remote, state = FakeRemote(lose_activate_reply=True), tmp_path / "state"
    with pytest.raises(OSError):
        sb_send.publish(content(tmp_path), state, remote)
    assert not (state / "sb-last-published.json").exists()
    remote.gen = GEN_B
    assert sb_send.publish(content(tmp_path), state, remote) == GEN_B
    # run 1: stage, activate (reply lost); run 2 reconciles GEN_A with ack before staging GEN_B
    assert remote.calls == ["stage", "activate", "ack", "stage", "activate", "ack"]
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_B


def test_pending_inflight_is_activated_on_reconcile(tmp_path):
    remote, state = FakeRemote(commit=False), tmp_path / "state"
    with pytest.raises(ValueError):
        sb_send.publish(content(tmp_path), state, remote)
    remote.commit = True
    assert sb_send.reconcile(state, remote) == GEN_A
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_A


def test_unknown_inflight_is_discarded(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-inflight.json").write_text(json.dumps({"generation": GEN_A}))
    assert sb_send.reconcile(state, FakeRemote()) is None
    assert not (state / "sb-inflight.json").exists() and not (state / "sb-last-published.json").exists()


class RestoreRemote(FakeRemote):
    """Mirrors sb-publish restore-previous: bound to (source, target), idempotent when already restored."""

    def __init__(self, committed, previous, lose_reply=False):
        super().__init__()
        self.committed, self.previous, self.lose_reply = committed, previous, lose_reply
        self.restore_args = None

    def run(self, args, stdin=None):
        if args[0] == "status":
            return json.dumps({"committed": self.committed, "previous": self.previous})
        if args[0] == "restore-previous":
            self.calls.append(args[0])
            self.restore_args = args
            source, target = args[1], args[2]
            if not (self.committed == target and self.previous == source):
                assert (self.committed, self.previous) == (source, target), "mismatched restore"
                self.committed, self.previous = target, source
            if self.lose_reply:
                self.lose_reply = False
                raise OSError("ssh reply lost")
            return self.committed
        return super().run(args, stdin)


def test_restore_previous_moves_mac_record_to_served_generation(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    assert sb_send.restore_previous(state, remote) == GEN_A
    assert remote.calls == ["restore-previous", "ack"]
    assert remote.restore_args == ["restore-previous", GEN_B, GEN_A]
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_A


def test_restore_previous_passes_release_id(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    remote.held = "rel-9"
    assert sb_send.restore_previous(state, remote, release_id="rel-9") == GEN_A
    assert remote.restore_args == ["restore-previous", GEN_B, GEN_A, "--release-id", "rel-9"]


def test_hold_refuses_before_reconcile_or_stage(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-inflight.json").write_text(json.dumps({"generation": GEN_A}))
    remote = FakeRemote()
    remote.held, remote.pending = "rel-9", GEN_A
    with pytest.raises(sb_send.Held):
        sb_send.publish(content(tmp_path), state, remote)
    assert remote.calls == [] and (state / "sb-inflight.json").exists()
    with pytest.raises(sb_send.Held):
        sb_send.restore_previous(state, remote)
    assert remote.calls == []


def test_matching_release_id_is_admitted_and_stray_id_refused(tmp_path):
    remote = FakeRemote()
    remote.held = "rel-9"
    assert sb_send.publish(content(tmp_path), tmp_path / "state", remote, release_id="rel-9") == GEN_A
    with pytest.raises(ValueError, match="no matching hold"):
        sb_send.publish(content(tmp_path), tmp_path / "state2", FakeRemote(), release_id="rel-9")


def test_restore_lost_reply_retry_stays_on_target(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A, lose_reply=True)
    with pytest.raises(OSError):
        sb_send.restore_previous(state, remote)
    assert remote.committed == GEN_A
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_B
    assert sb_send.restore_previous(state, remote) == GEN_A
    assert remote.committed == GEN_A and remote.previous == GEN_B
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_A
    assert not (state / "sb-restore.json").exists()


def test_restore_intent_dir_sync_failure_stops_before_oci(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    synced = []
    def failing_sync(directory):
        synced.append(directory)
        raise OSError("injected directory fsync failure")
    monkeypatch.setattr(sb_send, "_sync_dir", failing_sync)
    with pytest.raises(OSError, match="injected"):
        sb_send.restore_previous(state, remote)
    assert synced == [state] and remote.calls == [] and remote.committed == GEN_B


def test_restore_receipt_dir_sync_failure_keeps_intent(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    real, count = sb_send._sync_dir, []
    def second_fails(directory):
        count.append(directory)
        if len(count) == 2:  # 1 = intent written, 2 = receipt written
            raise OSError("injected directory fsync failure")
        real(directory)
    monkeypatch.setattr(sb_send, "_sync_dir", second_fails)
    with pytest.raises(OSError, match="injected"):
        sb_send.restore_previous(state, remote)
    assert remote.committed == GEN_A and (state / "sb-restore.json").exists()
    monkeypatch.setattr(sb_send, "_sync_dir", real)
    assert sb_send.restore_previous(state, remote) == GEN_A
    assert remote.committed == GEN_A and not (state / "sb-restore.json").exists()
    assert json.loads((state / "sb-last-published.json").read_text())["generation"] == GEN_A


def test_repeated_intent_sync_failure_never_reaches_oci(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    def failing_sync(directory):
        raise OSError("injected directory fsync failure")
    monkeypatch.setattr(sb_send, "_sync_dir", failing_sync)
    for _ in range(3):
        with pytest.raises(OSError, match="injected"):
            sb_send.restore_previous(state, remote)
    assert (state / "sb-restore.json").exists()  # visible but never trusted without a successful sync
    assert remote.calls == [] and remote.committed == GEN_B


def test_cleanup_failure_reports_success_and_retry_does_not_switch_back(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_B}))
    remote = RestoreRemote(GEN_B, GEN_A)
    real_remove = sb_send._remove
    def unlink_then_fail(path):
        path.unlink()
        raise OSError("injected cleanup sync failure")
    monkeypatch.setattr(sb_send, "_remove", unlink_then_fail)
    assert sb_send.restore_previous(state, remote) == GEN_A  # committed restore is not reported as a failure
    monkeypatch.setattr(sb_send, "_remove", real_remove)
    calls = list(remote.calls)
    # simulate the unlink not surviving a crash: the intent reappears
    (state / "sb-restore.json").write_text(json.dumps({"source": GEN_B, "target": GEN_A}))
    assert sb_send.restore_previous(state, remote) == GEN_A
    assert remote.calls == calls and remote.committed == GEN_A  # no OCI call, no switch back
    assert not (state / "sb-restore.json").exists()


def test_cleanup_only_branch_sync_failure_never_reverses(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-last-published.json").write_text(json.dumps({"generation": GEN_A}))
    (state / "sb-restore.json").write_text(json.dumps({"source": GEN_B, "target": GEN_A}))
    remote = RestoreRemote(GEN_A, GEN_B)  # OCI already restored to A
    real_remove = sb_send._remove
    def unlink_then_fail(path):
        path.unlink()
        raise OSError("injected cleanup sync failure")
    monkeypatch.setattr(sb_send, "_remove", unlink_then_fail)
    assert sb_send.restore_previous(state, remote) == GEN_A
    monkeypatch.setattr(sb_send, "_remove", real_remove)
    # the unlink did not survive: the intent reappears; every retry stays local and on A
    for _ in range(2):
        (state / "sb-restore.json").write_text(json.dumps({"source": GEN_B, "target": GEN_A}))
        assert sb_send.restore_previous(state, remote) == GEN_A
    assert remote.calls == [] and remote.committed == GEN_A


def test_records_are_directory_synced(tmp_path, monkeypatch):
    synced = []
    real = sb_send._sync_dir
    monkeypatch.setattr(sb_send, "_sync_dir", lambda d: (synced.append(d), real(d)))
    state = tmp_path / "state"
    sb_send.publish(content(tmp_path), state, FakeRemote())
    # inflight written, last-published written, inflight removed: each followed by a directory sync
    assert synced == [state, state, state]


def test_restore_previous_refuses_with_inflight(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb-inflight.json").write_text(json.dumps({"generation": GEN_A}))
    remote = RestoreRemote(GEN_B, GEN_A)
    with pytest.raises(ValueError, match="in-flight"):
        sb_send.restore_previous(state, remote)
    assert remote.calls == []


def test_invalid_generation_from_stage_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="invalid generation"):
        sb_send.publish(content(tmp_path), tmp_path / "state", FakeRemote(gen="../x"))


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def vault_repos(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    author = tmp_path / "author"
    subprocess.run(["git", "clone", str(origin), str(author)], check=True, capture_output=True)
    git(author, "config", "user.email", "test@example.com")
    git(author, "config", "user.name", "Test")
    (author / "note.md").write_text("first\n")
    git(author, "add", "note.md")
    git(author, "commit", "-m", "first")
    git(author, "push", "-u", "origin", "HEAD")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    vault = runtime / "vault"
    subprocess.run(["git", "clone", str(origin), str(vault)], check=True, capture_output=True)
    git(vault, "config", "user.email", "test@example.com")
    git(vault, "config", "user.name", "Test")
    (runtime / ".knowledge").mkdir()
    (runtime / ".knowledge/install.json").write_text('{"core": 1}\n')
    return author, vault, runtime / ".knowledge/bin/knowledge"


def push_note(author, text):
    (author / "note.md").write_text(text)
    git(author, "add", "note.md")
    git(author, "commit", "-m", "update")
    git(author, "push")
    return git(author, "rev-parse", "HEAD")


def test_refresh_vault_fast_forwards_local_origin(vault_repos):
    author, vault, _ = vault_repos
    commit = push_note(author, "updated\n")
    assert sb_send.refresh_vault(vault) == commit
    assert git(vault, "rev-parse", "HEAD") == commit
    assert (vault / "note.md").read_text() == "updated\n"


@pytest.mark.parametrize("dirty", ["tracked", "untracked", "ignored"])
def test_refresh_vault_refuses_dirty_worktree(vault_repos, dirty):
    author, vault, _ = vault_repos
    original = git(vault, "rev-parse", "HEAD")
    push_note(author, "upstream\n")
    if dirty == "ignored":
        (vault / ".git/info/exclude").write_text("ignored.md\n")
    (vault / {"tracked": "note.md", "untracked": "untracked.md", "ignored": "ignored.md"}[dirty]).write_text("local\n")
    with pytest.raises(ValueError, match="worktree is dirty"):
        sb_send.refresh_vault(vault)
    assert git(vault, "rev-parse", "HEAD") == original
    assert git(vault, "rev-parse", "@{upstream}") == original


def test_refresh_vault_refuses_divergence(vault_repos):
    author, vault, _ = vault_repos
    (vault / "local.md").write_text("local\n")
    git(vault, "add", "local.md")
    git(vault, "commit", "-m", "local")
    local = git(vault, "rev-parse", "HEAD")
    push_note(author, "upstream\n")
    with pytest.raises(ValueError, match="merge --ff-only"):
        sb_send.refresh_vault(vault)
    assert git(vault, "rev-parse", "HEAD") == local


def test_refresh_rejects_directory_inside_another_worktree(vault_repos):
    _, vault, _ = vault_repos
    nested = vault / "nested"
    nested.mkdir()
    with pytest.raises(ValueError, match="not the root"):
        sb_send.refresh_vault(nested)


def test_scheduled_publish_skips_unchanged_and_publishes_new_commit(tmp_path, vault_repos, monkeypatch, capsys):
    author, vault, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    prepared = []
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: prepared.append((k, c)))
    monkeypatch.setattr(sb_send, "CommandTransport", lambda prefix: remote)
    monkeypatch.setattr(sys, "argv", ["sb-send.py", str(src), "--knowledge", str(knowledge), "--state-dir", str(state)])
    assert sb_send.main() == 0
    assert capsys.readouterr().out == f"published {GEN_A}\n"
    first = json.loads((state / "sb-last-published.json").read_text())
    assert first == {"generation": GEN_A, "input_key": sb_send.input_key(git(vault, "rev-parse", "HEAD"), None, knowledge)}
    remote.calls.clear()
    assert sb_send.main() == 0
    assert capsys.readouterr().out == f"unchanged {GEN_A}\n"
    assert remote.calls == ["status"]
    assert len(prepared) == 1
    push_note(author, "changed\n")
    remote.gen = GEN_B
    remote.calls.clear()
    assert sb_send.main() == 0
    assert capsys.readouterr().out == f"published {GEN_B}\n"
    assert remote.calls == ["stage", "activate", "ack"]
    assert len(prepared) == 2
    second = json.loads((state / "sb-last-published.json").read_text())
    assert second["generation"] == GEN_B and second["input_key"] != first["input_key"]


def test_unchanged_key_requires_matching_remote_status(tmp_path, vault_repos, monkeypatch):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: None)
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_A)
    remote.committed = None
    remote.gen = GEN_B
    remote.calls.clear()
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_B)
    assert remote.calls == ["status", "stage", "activate", "ack"]


@pytest.mark.parametrize("change", ["blog_closed", "withdrawn"])
def test_closed_or_withdrawn_generation_is_republished(tmp_path, vault_repos, monkeypatch, change):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: None)
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_A)
    if change == "blog_closed":
        remote.phase = "blog_closed"
    else:
        remote.authorized.remove(GEN_A)
    remote.gen = GEN_B
    remote.calls.clear()
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_B)
    assert remote.calls == ["status", "stage", "activate", "ack"]


def test_core_change_forces_publish(tmp_path, vault_repos, monkeypatch):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: None)
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_A)
    path = knowledge.parent.parent / "install.json"
    path.write_bytes(path.read_bytes() + b"changed")
    remote.gen = GEN_B
    remote.calls.clear()
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_B)
    assert remote.calls == ["stage", "activate", "ack"]


@pytest.mark.parametrize("change", ["builder", "not_serving", "truthy_serving", "missing_generation", "missing_builder"])
def test_remote_builder_or_serving_change_forces_publish(tmp_path, vault_repos, monkeypatch, change):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: None)
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_A)
    if change == "builder":
        remote.builder = "builder-2"
    elif change == "not_serving":
        remote.serving = False
    elif change == "truthy_serving":
        remote.serving = 1
    elif change == "missing_generation":
        del remote.builders[GEN_A]
    else:
        remote.builder = None
    remote.gen = GEN_B
    remote.calls.clear()
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_B)
    assert remote.calls == ["status", "stage", "activate", "ack"]


@pytest.mark.parametrize("status", ['not json', '[]', '{"phase":"committed","authorized":"all"}'])
def test_invalid_remote_status_never_skips_or_stages(tmp_path, vault_repos, monkeypatch, status):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: None)
    assert sb_send.run_publish(knowledge, src, state, remote) == ("published", GEN_A)
    original_run = remote.run
    monkeypatch.setattr(remote, "run", lambda args, stdin=None: status if args == ["status"] else original_run(args, stdin))
    remote.calls.clear()
    with pytest.raises(ValueError):
        sb_send.run_publish(knowledge, src, state, remote)
    assert remote.calls == []


def test_input_key_does_not_depend_on_oci_builder_files(tmp_path, monkeypatch):
    installed = tmp_path / "repo/var/site/sb-installed"
    (installed / "site").mkdir(parents=True)
    knowledge = tmp_path / ".knowledge/bin/knowledge"
    knowledge.parent.parent.mkdir()
    (knowledge.parent.parent / "install.json").write_text("core")
    monkeypatch.setattr(sb_send, "HERE", installed)
    key = sb_send.input_key("commit", None, knowledge)
    path = installed / "site/sb-blog-nginx.conf"
    path.write_text("installed template")
    assert sb_send.input_key("commit", None, knowledge) == key
    path.write_text("changed template")
    assert sb_send.input_key("commit", None, knowledge) == key


def test_reconcile_preserves_input_key_and_skips_restage(tmp_path, vault_repos, monkeypatch):
    _, _, knowledge = vault_repos
    state, src, remote = tmp_path / "state", content(tmp_path), FakeRemote(lose_activate_reply=True)
    prepared = []
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: prepared.append(c))
    with pytest.raises(OSError, match="reply lost"):
        sb_send.run_publish(knowledge, src, state, remote)
    inflight = json.loads((state / "sb-inflight.json").read_text())
    assert "input_key" in inflight
    remote.calls.clear()
    assert sb_send.run_publish(knowledge, src, state, remote) == ("unchanged", GEN_A)
    assert remote.calls == ["ack", "status"]
    assert len(prepared) == 1
    assert json.loads((state / "sb-last-published.json").read_text()) == inflight


def test_hold_prevents_refresh_and_prepare(tmp_path, vault_repos, monkeypatch):
    author, vault, knowledge = vault_repos
    original = git(vault, "rev-parse", "HEAD")
    push_note(author, "upstream\n")
    remote = FakeRemote()
    remote.held = "release-1"
    monkeypatch.setattr(sb_send, "prepare", lambda *args: pytest.fail("prepared under hold"))
    with pytest.raises(sb_send.Held):
        sb_send.run_publish(knowledge, content(tmp_path), tmp_path / "state", remote)
    assert git(vault, "rev-parse", "HEAD") == original
    assert git(vault, "rev-parse", "@{upstream}") == original
    assert remote.calls == []


def test_vault_changes_during_prepare_prevent_stage(tmp_path, vault_repos, monkeypatch):
    _, vault, knowledge = vault_repos
    remote = FakeRemote()
    monkeypatch.setattr(sb_send, "prepare", lambda k, c: (vault / "note.md").write_text("dirty\n"))
    with pytest.raises(ValueError, match="worktree is dirty"):
        sb_send.run_publish(knowledge, content(tmp_path), tmp_path / "state", remote)
    assert remote.calls == []


def test_input_key_covers_all_export_inputs(tmp_path, monkeypatch):
    script, manifest, brand = tmp_path / "sb_export.py", tmp_path / "manifest", tmp_path / "brand"
    brand.mkdir()
    script.write_text("exporter")
    manifest.write_text("manifest")
    for name in sb_send.sb_export.BRAND_FILES:
        (brand / name).write_text(name)
    monkeypatch.setattr(sb_send.sb_export, "__file__", str(script))
    monkeypatch.setattr(sb_send.sb_export, "LIBRARY_MANIFEST", manifest)
    monkeypatch.setattr(sb_send.sb_export, "BRAND_DIR", brand)
    knowledge = tmp_path / ".knowledge/bin/knowledge"
    knowledge.parent.parent.mkdir()
    (knowledge.parent.parent / "install.json").write_text("core")
    key = sb_send.input_key("commit", None, knowledge)
    assert sb_send.input_key("commit", None, knowledge) == key
    assert sb_send.input_key("other", None, knowledge) != key
    assert sb_send.input_key("commit", "release", knowledge) != key
    for path in [script, manifest, *(brand / name for name in sb_send.sb_export.BRAND_FILES)]:
        original = path.read_bytes()
        path.write_bytes(original + b"changed")
        assert sb_send.input_key("commit", None, knowledge) != key
        path.unlink()
        with pytest.raises(FileNotFoundError):
            sb_send.input_key("commit", None, knowledge)
        path.write_bytes(original)
