import fcntl
import hashlib
import http.server
import importlib.util
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import threading
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('sb_publish', ROOT / 'ops/sb-publish.py')
publish = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publish)


class FakeRuntime:
    def __init__(self):
        self.route = None
        self.calls = []
        self.fail = None
        self.bad_check = False

    def step(self, name, gen=None):
        self.calls.append((name, gen))
        if self.fail == name:
            self.fail = None
            raise RuntimeError('injected ' + name)

    def close(self):
        self.step('close')
        self.route = None

    def reload(self, root):
        self.step('reload', root.name)
        self.route = root.name

    def check(self, origin):
        self.step('check', self.route)
        assert origin == 'http://127.0.0.1:8080'
        if self.bad_check:
            self.bad_check = False
            return ['denied path was accessible']
        return []


@pytest.fixture
def setup(tmp_path):
    runtime = FakeRuntime()
    pub = publish.Publisher(tmp_path / 'project', runtime, hold_files=[tmp_path / 'hold-1', tmp_path / 'hold-2'])
    def make(label):
        src = tmp_path / ('source-' + label)
        src.mkdir()
        (src / 'index.md').write_text('---\ntitle: ' + label + '\n---\n![image](assets/photo.png)\n')
        (src / 'assets').mkdir()
        (src / 'assets/photo.png').write_bytes(label.encode())
        out = tmp_path / ('export-' + label)
        publish.sb_export.export(src, out)
        archive = tmp_path / (label + '.tar')
        with tarfile.open(archive, 'w') as tar:
            for item in sorted(out.iterdir()):
                tar.add(item, arcname=item.name)
        return archive, out
    return pub, runtime, make


def stage_activate(pub, archive):
    gen = pub.stage(archive)
    assert pub.activate() == gen
    return gen


def write_hold(path, release='release-1', held_at='2026-12-08T00:00:00Z'):
    path.write_text(json.dumps({'schema': 'knowledge-release-hold/1', 'release_id': release,
                                'held_at': held_at, 'allow': []}))
    path.chmod(0o400)


def test_successive_activations_and_ack(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    assert pub.state()['previous'] == a
    archive, _ = make('c')
    c = pub.stage(archive)
    assert pub.state()['builders'][c] == publish.BUILDER
    assert pub.ack(c) == 'pending'
    assert pub.ack(b) == 'ok'
    assert pub.ack('0' * 32) == 'unknown'
    assert pub.activate() == c
    state = pub.state()
    assert (state['committed'], state['previous'], state['pending'], state['phase']) == (c, b, None, 'committed')
    assert runtime.route == c
    assert (pub.project / 'current').readlink() == Path('.sb.gen') / c
    assert pub.ack(c) == 'ok' and pub.ack(a) == 'unknown'
    assert {path.name for path in pub.generations.iterdir()} == {b, c}
    assert set(state['authorized']) == {b, c} and set(state['descriptors']) == {b, c}
    assert state['builders'] == {b: publish.BUILDER, c: publish.BUILDER}
    root = pub.generations / c
    allow = (root / 'allow.map.conf').read_text()
    assert '"/.fs/index.md" 1;' not in allow
    assert '"/.fs/assets/photo.png" 1;' in allow
    assert '"/assets/photo.png" 1;' in allow
    assert '"/index.md" 1;' not in allow
    page = hashlib.sha256(b'index.md').hexdigest() + '.html'
    assert f'"/index" {page};' in allow
    assert f'"/" {page};' in allow
    static = root / 'static'
    assert (static / page).is_file()
    assert {name for name in ('reader.js', 'reader.css', 'search.json') if (static / name).is_file()} == {
        'reader.js', 'reader.css', 'search.json'
    }
    nginx = (root / 'nginx.conf').read_text()
    assert str(root / 'allow.map.conf') in nginx and str(root / 'redirects.map.conf') in nginx
    assert str(root / 'web') in nginx and str(root / 'space') + '/' in nginx and str(static) in nginx
    assert not any(token in nginx for token in ('@READER@', '@WEB@', '@SPACE@', '@STATIC@'))
    assert pub.verify(state, c) == root


@pytest.mark.parametrize('failure', ['reload', 'check'])
def test_failed_activation_restores_last_commit(setup, failure):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    c = pub.stage(make('c')[0])
    if failure == 'check':
        runtime.bad_check = True
    else:
        runtime.fail = failure
    with pytest.raises((RuntimeError, ValueError)):
        pub.activate()
    state = pub.state()
    assert (state['committed'], state['previous'], state['pending'], state['phase']) == (b, a, None, 'rolled_back')
    assert runtime.route == b
    assert pub.ack(c) == 'unknown'


def test_failed_activations_prune_generations(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    for label in ('c', 'd', 'e'):
        pub.stage(make(label)[0])
        runtime.fail = 'reload'
        with pytest.raises(RuntimeError, match='injected reload'):
            pub.activate()
        assert {path.name for path in pub.generations.iterdir()} == {a, b}
        assert set(pub.state()['authorized']) == {a, b}
        assert set(pub.state()['builders']) == {a, b}


def test_failed_rollback_prunes_and_preserves_original_error(setup, monkeypatch, capsys):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    pub.withdraw(a)
    b = pub.stage(make('b')[0])
    runtime.fail = 'reload'
    with pytest.raises(RuntimeError, match='injected reload'):
        pub.activate()
    assert not (pub.generations / b).exists()
    assert pub.state()['phase'] == 'blog_closed'
    pub.stage(make('c')[0])
    runtime.fail = 'reload'
    monkeypatch.setattr(pub, 'prune', lambda state: (_ for _ in ()).throw(ValueError('prune error')))
    with pytest.raises(RuntimeError, match='injected reload'):
        pub.activate()
    assert 'prune error' in capsys.readouterr().err


def test_restore_previous_serves_exact_prior_descriptor(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    descriptor_a = (pub.generations / a / 'descriptor.json').read_bytes()
    assert pub.restore_previous(b, a) == a
    state = pub.state()
    assert (state['committed'], state['previous'], state['phase']) == (a, b, 'committed')
    assert runtime.route == a
    assert (pub.generations / a / 'descriptor.json').read_bytes() == descriptor_a
    assert pub.ack(a) == 'ok'
    # retry after a lost reply: same pair is a no-op, never a switch back to b
    calls = len(runtime.calls)
    assert pub.restore_previous(b, a) == a
    assert pub.state()['committed'] == a and runtime.calls[calls:] == [] and runtime.route == a
    # a pair that names neither the current transition nor its completed form is refused without touching traffic
    with pytest.raises(ValueError, match='does not match'):
        pub.restore_previous(b, '0' * 32)
    with pytest.raises(ValueError, match='does not match'):
        pub.restore_previous('0' * 32, b)
    assert runtime.calls[calls:] == []


def test_hold_reports_release_id(setup):
    pub, runtime, make = setup
    assert pub.hold() == ''
    path = pub.hold_files[0]
    write_hold(path, 'rel-9')
    assert pub.hold() == 'rel-9'
    path.chmod(0o600)
    with pytest.raises(ValueError):
        pub.hold()


def test_restore_previous_refuses_pending_transaction(setup):
    pub, runtime, make = setup
    stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    a = pub.state()['previous']
    c = pub.stage(make('c')[0])
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='in progress'):
        pub.restore_previous(b, a)
    state = pub.state()
    assert (state['committed'], state['pending'], state['phase']) == (b, c, 'staged') and runtime.calls[calls:] == []
    assert pub.activate() == c


def test_restore_previous_refuses_withdrawn_or_tampered_without_traffic_change(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    calls = len(runtime.calls)
    pub.withdraw(a)
    with pytest.raises(ValueError, match='not authorized'):
        pub.restore_previous(b, a)
    pub2_state = pub.state()
    assert pub2_state['committed'] == b and runtime.calls[calls:] == []
    # tampered previous: refused before any close/reload
    c = stage_activate(pub, make('c')[0])
    (pub.generations / b / 'space' / 'index.md').write_text('tampered')
    calls = len(runtime.calls)
    with pytest.raises(ValueError):
        pub.restore_previous(c, b)
    assert pub.state()['committed'] == c and runtime.calls[calls:] == [] and runtime.route == c


def test_withdraw_previous_and_failed_replacement_closes(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    pub.withdraw(a)
    assert runtime.route is None and pub.state()['phase'] == 'blog_closed'
    b = pub.stage(make('b')[0])
    runtime.fail = 'reload'
    with pytest.raises(RuntimeError):
        pub.activate()
    assert runtime.route is None
    assert pub.state()['phase'] == 'blog_closed'
    assert a not in pub.state()['authorized']
    assert not any(name == 'reload' and gen == a for name, gen in runtime.calls[runtime.calls.index(('reload', b)) + 1:])


def test_withdraw_committed_preserves_other_auth_and_closes(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    pub.withdraw(b)
    assert pub.state()['phase'] == 'blog_closed'
    assert a in pub.state()['authorized'] and b not in pub.state()['authorized']
    assert runtime.route is None


def test_crash_switching_boot_uses_committed_only(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = pub.stage(make('b')[0])
    state = pub.state()
    pub.save(state, 'switching')
    runtime.route = b
    runtime.calls.clear()
    assert pub.boot()
    assert runtime.calls[0] == ('close', None)
    assert not any(name == 'reload' and gen == b for name, gen in runtime.calls)
    assert runtime.route == a and pub.state()['pending'] is None
    assert pub.state()['phase'] == 'committed' and pub.ack(b) == 'unknown'


def test_boot_reopens_committed_even_with_invalid_hold(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = pub.stage(make('b')[0])
    write_hold(pub.hold_files[1])
    runtime.route = b
    assert pub.boot()
    assert runtime.route == a
    assert pub.state()['pending'] is None


def test_boot_unauthorized_closes(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    state = pub.state()
    state['authorized'].remove(a)
    pub.save(state)
    runtime.calls.clear()
    assert not pub.boot()
    assert runtime.route is None
    assert pub.state()['phase'] == 'blog_closed'
    assert not any(name == 'reload' for name, _ in runtime.calls)


def test_hold_stage_and_matching_release(setup):
    pub, _, make = setup
    archive, _ = make('a')
    for path in pub.hold_files:
        write_hold(path)
    with pytest.raises(ValueError, match='held'):
        pub.stage(archive)
    with pytest.raises(ValueError, match='held'):
        pub.stage(archive, 'wrong')
    gen = pub.stage(archive, 'release-1')
    assert pub.ack(gen) == 'pending'
    assert pub.state()['release_id'] == 'release-1'
    assert pub.activate() == gen
    assert pub.state()['release_id'] is None


def test_hold_arriving_after_stage_blocks_activation_without_touching_traffic(setup):
    pub, runtime, make = setup
    old = stage_activate(pub, make('old')[0])
    gen = pub.stage(make('new')[0])
    write_hold(pub.hold_files[0])
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='held'):
        pub.activate()
    assert len(runtime.calls) == calls and runtime.route == old
    assert pub.state()['phase'] == 'staged' and pub.state()['pending'] == gen
    pub.hold_files[0].unlink()
    assert pub.activate() == gen


def test_matching_release_staged_before_hold_is_accepted(setup):
    pub, _, make = setup
    gen = pub.stage(make('a')[0], 'release-1')
    write_hold(pub.hold_files[0])
    assert pub.activate() == gen


@pytest.mark.parametrize('kind', ['symlink', 'directory', 'mode', 'invalid', 'duplicate'])
def test_unsafe_hold_refused_at_stage_and_activation(setup, kind):
    pub, runtime, make = setup
    archive = make('a')[0]
    gen = pub.stage(archive, 'release-1')
    path = pub.hold_files[0]
    if kind == 'symlink':
        path.symlink_to(path.parent / 'missing')
    elif kind == 'directory':
        path.mkdir()
    else:
        if kind == 'mode':
            write_hold(path)
        else:
            path.write_text('{"release_id": "release-1", "release_id": "release-1"}' if kind == 'duplicate'
                            else '{"release_id": 7}')
        path.chmod(0o600 if kind == 'mode' else 0o400)
    with pytest.raises(ValueError):
        pub.stage(archive, 'release-1')
    calls = len(runtime.calls)
    with pytest.raises(ValueError):
        pub.activate()
    assert len(runtime.calls) == calls and pub.state()['pending'] == gen


@pytest.mark.parametrize('kind', ['release', 'timestamp', 'second-only', 'second-mode'])
def test_invalid_hold_pair_refused_at_all_gates(setup, kind):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    archive = make('c')[0]
    gen = pub.stage(archive, 'release-1')
    first, second = pub.hold_files
    if kind != 'second-only':
        write_hold(first)
    write_hold(second, 'other' if kind == 'release' else 'release-1',
               '2026-12-08T00:00:01Z' if kind == 'timestamp' else '2026-12-08T00:00:00Z')
    if kind == 'second-mode':
        second.chmod(0o600)
    calls = len(runtime.calls)
    with pytest.raises(ValueError):
        pub.hold()
    with pytest.raises(ValueError):
        pub.stage(archive, 'release-1')
    with pytest.raises(ValueError):
        pub.activate()
    with pytest.raises(ValueError):
        pub.restore_previous(b, a, 'release-1')
    assert len(runtime.calls) == calls
    assert pub.state()['pending'] == gen


def test_hold_blocks_restore_including_idempotent_retry(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    write_hold(pub.hold_files[0])
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='held'):
        pub.restore_previous(b, a)
    assert len(runtime.calls) == calls
    pub.hold_files[0].unlink()
    assert pub.restore_previous(b, a) == a
    write_hold(pub.hold_files[0])
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='held'):
        pub.restore_previous(b, a)
    assert len(runtime.calls) == calls


def test_restore_matching_release_hold_and_retry(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    for path in pub.hold_files:
        write_hold(path)
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='held'):
        pub.restore_previous(b, a, 'wrong')
    assert len(runtime.calls) == calls and runtime.route == b
    assert pub.restore_previous(b, a, 'release-1') == a
    calls = len(runtime.calls)
    with pytest.raises(ValueError, match='held'):
        pub.restore_previous(b, a, 'wrong')
    assert pub.restore_previous(b, a, 'release-1') == a
    assert len(runtime.calls) == calls
    for path in pub.hold_files:
        path.unlink()
    assert pub.restore_previous(a, b, 'release-1') == b
    with pytest.raises(ValueError, match='invalid release id'):
        pub.restore_previous(b, a, '')


def test_restore_cli_release_id(setup):
    pub, _, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    for path in pub.hold_files:
        write_hold(path)
    assert pub.restore_previous(b, a, 'release-1') == a
    command = [sys.executable, str(ROOT / 'ops/sb-publish.py'), '--project', str(pub.project)]
    for path in pub.hold_files:
        command += ['--hold-file', str(path)]
    for name in ('close', 'reload', 'check'):
        command += ['--' + name + '-command', 'true']
    command += ['restore-previous', b, a, '--release-id']
    result = subprocess.run(command + ['wrong'], capture_output=True, text=True)
    assert result.returncode != 0 and 'held' in result.stderr
    result = subprocess.run(command + ['release-1'], capture_output=True, text=True, check=True)
    assert result.stdout == a + '\n'


def test_hold_cli_reads_entire_pair(setup):
    pub, _, _ = setup
    command = [sys.executable, str(ROOT / 'ops/sb-publish.py'), '--project', str(pub.project)]
    for path in pub.hold_files:
        command += ['--hold-file', str(path)]
    command += ['hold']
    assert subprocess.run(command, capture_output=True, text=True, check=True).stdout == '\n'
    for path in pub.hold_files:
        write_hold(path)
    assert subprocess.run(command, capture_output=True, text=True, check=True).stdout == 'release-1\n'
    pub.hold_files[0].unlink()
    assert subprocess.run(command, capture_output=True, text=True).returncode != 0


def test_deploy_hold_waits_for_site_lock_and_rejects_symlink(tmp_path):
    runtime = tmp_path / 'knowledge'
    runtime.mkdir()
    (runtime / 'writer.lock').touch()
    project = tmp_path / 'project'
    project.mkdir()
    lock_path = project / '.site.lock'
    script = (ROOT / 'ops/deploy.sh').read_text()
    script = script.replace('/home/ubuntu/quartz-site/.knowledge', str(runtime))
    script = script.replace('/home/ubuntu/sb-site/.site.lock', str(lock_path))
    fixture = tmp_path / 'deploy.sh'
    fixture.write_text(script)
    command = ['bash', '-c', 'source "$1"; hold_knowledge_runtime cutover installer-stage,site-release "$2"',
               'test', str(fixture), str(runtime)]
    with lock_path.open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(.3)
            assert process.poll() is None
            assert not (runtime / 'release-hold.json').exists()
            fcntl.flock(lock, fcntl.LOCK_UN)
            out, err = process.communicate(timeout=5)
            assert process.returncode == 0, out + err
            assert (runtime / 'release-hold.json').exists()
        finally:
            if process.poll() is None:
                fcntl.flock(lock, fcntl.LOCK_UN)
                process.kill()
                process.communicate(timeout=5)
    (runtime / 'release-hold.json').unlink()
    lock_path.unlink()
    target = tmp_path / 'target'
    target.touch()
    lock_path.symlink_to(target)
    assert subprocess.run(command, capture_output=True, text=True).returncode != 0
    assert not (runtime / 'release-hold.json').exists()
    lock_path.unlink()
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert lock_path.stat().st_mode & 0o777 == 0o600
    assert (runtime / 'release-hold.json').exists()


def test_pruning_preserves_restore_and_failure_does_not_fail_commit(setup, monkeypatch, capsys):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    original = publish.shutil.rmtree

    def fail_prune(path, *args, **kwargs):
        if path == pub.generations / a:
            raise OSError('injected deletion failure')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(publish.shutil, 'rmtree', fail_prune)
    c = stage_activate(pub, make('c')[0])
    assert 'injected deletion failure' in capsys.readouterr().err
    assert (pub.generations / a).is_dir()
    assert set(pub.state()['authorized']) == {b, c}
    monkeypatch.setattr(publish.shutil, 'rmtree', original)
    assert pub.restore_previous(c, b) == b
    assert {path.name for path in pub.generations.iterdir()} == {b, c}
    assert runtime.route == b and pub.state()['previous'] == c


def test_prune_does_not_reauthorize_withdrawn_previous(setup):
    pub, _, make = setup
    a = stage_activate(pub, make('a')[0])
    b = stage_activate(pub, make('b')[0])
    pub.withdraw(b)
    c = stage_activate(pub, make('c')[0])
    state = pub.state()
    assert {path.name for path in pub.generations.iterdir()} == {b, c}
    assert set(state['descriptors']) == {b, c}
    assert state['authorized'] == [c] and a not in state['descriptors']
    with pytest.raises(ValueError, match='not authorized'):
        pub.restore_previous(c, b)


def test_existing_state_without_release_id_remains_readable(setup):
    pub, _, make = setup
    gen = pub.stage(make('a')[0])
    state = pub.state()
    del state['release_id']
    del state['builders']
    (pub.project / 'state.json').write_bytes(publish.canonical(state))
    assert pub.state()['release_id'] is None
    assert pub.state()['builders'] == {}
    assert pub.activate() == gen


def test_builder_hash_uses_exact_source_bytes():
    paths = (ROOT / 'ops/sb-publish.py', ROOT / 'site/sb_export.py',
             ROOT / 'site/sb-blog-nginx.conf', ROOT / 'site/sb/library-manifest.txt',
             ROOT / 'site/reader_ui.py', ROOT / 'site/static_reader.py')
    assert publish.BUILDER == hashlib.sha256(b''.join(path.read_bytes() for path in paths)).hexdigest()


@pytest.mark.parametrize('builders', [[], {'0' * 32: 'invalid'}, {'invalid': '0' * 64}])
def test_invalid_builders_are_rejected(setup, builders):
    pub, _, _ = setup
    state = pub.state()
    state['builders'] = builders
    (pub.project / 'state.json').write_bytes(publish.canonical(state))
    with pytest.raises(ValueError, match='invalid authorization state'):
        pub.state()


def test_serving_timeout_returns_false(monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs['timeout'] == 5
        raise TimeoutError('timed out')

    monkeypatch.setattr(publish.http.client, 'HTTPConnection', timeout)
    assert publish.serving('http://127.0.0.1:1234') is False


def test_serving_deadline_with_trickling_response():
    stop = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                self.wfile.write(b'HTTP/1.1 200 OK\r\nX-Slow: ')
                while not stop.wait(.25):
                    self.wfile.write(b'x')
                    self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            start = time.monotonic()
            assert publish.serving('http://127.0.0.1:' + str(server.server_port)) is False
            assert 4.5 <= time.monotonic() - start < 7
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=5)


def test_status_reports_origin_and_releases_locks(setup):
    pub, _, make = setup
    gen = stage_activate(pub, make('a')[0])
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        status = 200

        def do_GET(self):
            acquired = []
            for name in ('.site.lock', '.writer.lock'):
                with (pub.project / name).open('r+') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired.append(True)
                    except BlockingIOError:
                        acquired.append(False)
            requests.append((self.path, acquired))
            self.send_response(self.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    def status(origin):
        command = [sys.executable, str(ROOT / 'ops/sb-publish.py'), '--project', str(pub.project),
                   '--origin', origin]
        for path in pub.hold_files:
            command += ['--hold-file', str(path)]
        return json.loads(subprocess.run(command + ['status'], capture_output=True, text=True, check=True).stdout)

    with http.server.HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = 'http://127.0.0.1:' + str(server.server_port)
            state = status(origin)
            assert state['builder'] == publish.BUILDER and state['builders'] == {gen: publish.BUILDER}
            assert state['committed'] == gen and state['serving'] is True
            Handler.status = 503
            assert status(origin)['serving'] is False
            Handler.status = 302
            assert status(origin)['serving'] is False
            assert requests == [('/', [True, True])] * 3
        finally:
            server.shutdown()
            thread.join(timeout=5)
    with socket.socket() as closed:
        closed.bind(('127.0.0.1', 0))
        assert status('http://127.0.0.1:' + str(closed.getsockname()[1]))['serving'] is False


def test_tampered_archive_and_rollback(setup):
    pub, runtime, make = setup
    archive, out = make('bad')
    (out / 'space/index.md').write_text('tampered')
    with tarfile.open(archive, 'w') as tar:
        for item in sorted(out.iterdir()):
            tar.add(item, arcname=item.name)
    with pytest.raises(ValueError, match='export check failed'):
        pub.stage(archive)
    assert pub.state()['pending'] is None
    a = stage_activate(pub, make('a')[0])
    (pub.generations / a / 'web/index.xml').write_text('tampered')
    b = pub.stage(make('b')[0])
    runtime.fail = 'reload'
    with pytest.raises(RuntimeError):
        pub.activate()
    assert pub.state()['phase'] == 'blog_closed' and runtime.route is None
    assert not any(name == 'reload' and gen == a for name, gen in runtime.calls[runtime.calls.index(('reload', b)) + 1:])


@pytest.mark.parametrize('name,kind', [('../escape', 'file'), ('space/link', 'link'), ('space/../../escape', 'file')])
def test_rejects_unsafe_tar_members(setup, tmp_path, name, kind):
    pub, _, _ = setup
    archive = tmp_path / 'unsafe.tar'
    with tarfile.open(archive, 'w') as tar:
        entry = tarfile.TarInfo(name)
        if kind == 'link':
            entry.type = tarfile.SYMTYPE
            entry.linkname = '/etc/passwd'
            tar.addfile(entry)
        else:
            entry.size = 1
            tar.addfile(entry, io.BytesIO(b'x'))
    with pytest.raises(ValueError, match='unsafe archive'):
        pub.stage(archive)
    assert not (tmp_path / 'escape').exists()


def test_redirect_map_must_match_manifest(setup):
    pub, _, make = setup
    archive, out = make('a')
    (out / 'redirects.map.conf').write_text('malicious directive')
    with tarfile.open(archive, 'w') as tar:
        for item in sorted(out.iterdir()):
            tar.add(item, arcname=item.name)
    with pytest.raises(ValueError, match='redirect map mismatch'):
        pub.stage(archive)


def test_stage_then_tamper_refuses_candidate_and_recovers(setup):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = pub.stage(make('b')[0])
    (pub.generations / b / 'space/index.md').write_text('changed')
    runtime.calls.clear()
    with pytest.raises(ValueError, match='generation tree mismatch'):
        pub.activate()
    assert runtime.route == a and pub.state()['phase'] == 'rolled_back'
    assert not any(name == 'reload' and gen == b for name, gen in runtime.calls)


def test_phases_precede_runtime_hooks(setup):
    pub, runtime, make = setup
    gen = pub.stage(make('a')[0])
    original_step = runtime.step

    def inspect(name, generation=None):
        phase = pub.state()['phase']
        if name == 'close':
            assert phase == 'switching'
        if name in ('reload', 'check'):
            assert phase == 'verifying'
        original_step(name, generation)

    runtime.step = inspect
    assert pub.activate() == gen


def test_uncertain_commit_failure_closes_and_boot_reconciles(setup, monkeypatch):
    pub, runtime, make = setup
    a = stage_activate(pub, make('a')[0])
    b = pub.stage(make('b')[0])
    original_save = pub.save

    def fail_after_commit(state, phase=None):
        original_save(state, phase)
        if phase == 'committed':
            raise OSError('injected fsync uncertainty')

    monkeypatch.setattr(pub, 'save', fail_after_commit)
    with pytest.raises(OSError, match='uncertainty'):
        pub.activate()
    assert runtime.route is None
    monkeypatch.setattr(pub, 'save', original_save)
    assert pub.boot()
    assert runtime.route == b
    assert pub.state()['previous'] == a


def test_command_checker_must_return_json_array():
    runtime = publish.CommandRuntime({'check': [sys.executable, '-c', 'print("[]")']}, 'http://127.0.0.1:8080')
    assert runtime.check('http://127.0.0.1:8080') == []
    runtime.commands['check'] = [sys.executable, '-c', 'print("{}")']
    with pytest.raises(ValueError, match='JSON array'):
        runtime.check('http://127.0.0.1:8080')
    runtime.commands['check'] = [sys.executable, '-c', 'pass']
    with pytest.raises(ValueError):
        runtime.check('http://127.0.0.1:8080')


def test_publisher_cli_exposes_only_static_runtime_hooks():
    result = subprocess.run([sys.executable, str(ROOT / 'ops/sb-publish.py'), '--help'],
                            capture_output=True, text=True, check=True)
    for name in ('--close-command', '--reload-command', '--check-command'):
        assert name in result.stdout
    for name in ('--reader', '--stop-command', '--start-command', '--ready-command'):
        assert name not in result.stdout


def test_allow_maps_admit_only_attachments_and_map_static_pages():
    text = publish.allow_map({'index.md': 'x', 'notes/with.dot.md': 'note',
                              'Library/Std/Plugs/index.plug.js': 'y', 'assets/photo.png': 'z'})
    fs, asset, pages = text.split('map $uri $sb_fs_allowed', 1)[1].split('map $uri $sb_fs_allowed_asset', 1)[0], \
        text.split('map $uri $sb_fs_allowed_asset', 1)[1].split('map $uri $sb_page', 1)[0], \
        text.split('map $uri $sb_page', 1)[1]
    assert '"/.fs/assets/photo.png" 1;' in fs
    assert 'index.md' not in fs and 'index.plug.js' not in fs
    assert '"/assets/photo.png" 1;' in asset
    assert 'index.md' not in asset and 'index.plug.js' not in asset
    page = hashlib.sha256(b'index.md').hexdigest() + '.html'
    assert f'"/index" {page};' in pages and f'"/" {page};' in pages
    nested_page = hashlib.sha256(b'notes/with.dot.md').hexdigest() + '.html'
    assert f'"/notes/with.dot" {nested_page};' in pages
    assert '"/Library/Std/Plugs/index.plug.js"' not in text
