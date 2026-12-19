#!/usr/bin/env python3
"""Build static Vault generations and switch the isolated blog ingress."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.parse
import uuid

ROOT = Path(__file__).resolve().parents[1]
# Every generation-building input is read once into memory; the builder digest and the rendered generation come from
# these same bytes, so a concurrent `oci-sb install` cannot make the stamp describe different code than the output.
_SELF = Path(__file__).read_bytes()
_EXPORTER = (ROOT / 'site/sb_export.py').read_bytes()
TEMPLATE = (ROOT / 'site/sb-blog-nginx.conf').read_bytes()
LIBRARY = (ROOT / 'site/sb/library-manifest.txt').read_bytes()
UI = (ROOT / 'site/reader_ui.py').read_bytes()
RENDERER = (ROOT / 'site/static_reader.py').read_bytes()
BUILDER = hashlib.sha256(_SELF + _EXPORTER + TEMPLATE + LIBRARY + UI + RENDERER).hexdigest()


def snapshot(name, source):
    path = str(ROOT / 'site' / (name + '.py'))
    spec = importlib.util.spec_from_loader(name, loader=None, origin=path)
    module = importlib.util.module_from_spec(spec)
    module.__file__ = path
    exec(compile(source, path, 'exec'), module.__dict__)
    return module


sb_export = snapshot('sb_export', _EXPORTER)
sb_export.LIBRARY_TEXT = LIBRARY.decode('utf-8')
HEX = re.compile(r'[0-9a-f]{32}\Z')
PHASES = {'idle', 'staged', 'switching', 'verifying', 'committed', 'rolled_back', 'blog_closed'}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique_pairs)


def serving(origin):
    done = threading.Event()
    result = [False]
    connection = [None]

    def check():
        try:
            url = urllib.parse.urlsplit(origin.rstrip('/') + '/')
            if url.scheme not in {'http', 'https'} or not url.hostname:
                return
            connection_class = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
            connection[0] = connection_class(url.hostname, url.port, timeout=5)
            connection[0].request('GET', urllib.parse.urlunsplit(('', '', url.path, url.query, '')))
            result[0] = connection[0].getresponse().status == 200
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            if connection[0] is not None:
                connection[0].close()
            done.set()

    threading.Thread(target=check, daemon=True).start()
    if not done.wait(5):
        sock = connection[0].sock if connection[0] is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return False
    return result[0]


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, data):
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def tree(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError('generation is not a directory')
    result = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            item = Path(directory) / name
            if item.is_symlink():
                raise ValueError('symlink in generation')
            if item.is_dir():
                continue
            if not item.is_file():
                raise ValueError('non-regular generation member')
            relative = item.relative_to(root).as_posix()
            if relative != 'descriptor.json':
                result[relative] = hashlib.sha256(item.read_bytes()).hexdigest()
    return result


def quote_nginx(value):
    if any(ord(ch) < 32 or ord(ch) == 127 or ch == '$' for ch in value):
        raise ValueError('unsafe nginx value')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def allow_map(manifest):
    paths = sorted(manifest)
    for path in paths:
        quote_nginx(path)
    def block(variable, prefix, selected):
        return '\n'.join([f'map $uri ${variable} {{', '  default 0;'] +
                         [f'  {quote_nginx(prefix + p)} 1;' for p in selected] + ['}'])
    assets = [p for p in paths if Path(p).suffix.lower() in sb_export.ASSET_MIME]
    pages = ['map $uri $sb_page {', '  default "";']
    for path in paths:
        if path.endswith('.md'):
            filename = hashlib.sha256(path.encode()).hexdigest() + '.html'
            pages.append(f'  {quote_nginx("/" + path[:-3])} {filename};')
            if path == 'index.md':
                pages.append(f'  "/" {filename};')
    pages.append('}')
    return '\n'.join([block('sb_fs_allowed', '/.fs/', assets),
                      block('sb_fs_allowed_asset', '/', assets), *pages, ''])


def unpack(archive, target):
    seen = set()
    # '-' reads the archive stream from stdin (the Mac sender pipes it over SSH).
    opened = tarfile.open(fileobj=sys.stdin.buffer, mode='r|*') if str(archive) == '-' else tarfile.open(archive, 'r:*')
    with opened as tar:
        for member in tar:
            name = member.name.rstrip('/')
            parts = name.split('/')
            if (not name or name.startswith('/') or '\\' in name or
                    any(p in ('', '.', '..') for p in parts) or name in seen or
                    parts[0] not in {'space', 'web', 'manifest.json', 'redirects.map.conf'} or
                    not (member.isfile() or member.isdir())):
                raise ValueError('unsafe archive member')
            if parts[0] in {'manifest.json', 'redirects.map.conf'} and (len(parts) != 1 or not member.isfile()):
                raise ValueError('invalid archive layout')
            seen.add(name)
            dest = target.joinpath(*parts)
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError('missing archive data')
                with source, dest.open('xb') as out:
                    shutil.copyfileobj(source, out)


def sync_tree(root):
    for directory, _, files in os.walk(root, topdown=False):
        for name in files:
            with (Path(directory) / name).open('rb') as stream:
                os.fsync(stream.fileno())
        sync_dir(Path(directory))


class CommandRuntime:
    """Fence traffic with close, switch with reload, verify via JSON check."""
    def __init__(self, commands, origin):
        self.commands = commands
        self.origin = origin

    def run(self, name, generation=None, capture=False):
        env = os.environ.copy()
        env.update(SB_NGINX_CONF=str(generation / 'nginx.conf') if generation else '',
                   SB_ORIGIN=self.origin)
        result = subprocess.run(self.commands[name], env=env, check=True,
                                stdout=subprocess.PIPE if capture else None)
        return result.stdout if capture else None

    def close(self): self.run('close')
    def reload(self, generation): self.run('reload', generation)
    def check(self, origin):
        result = parse(self.run('check', capture=True))
        if not isinstance(result, list):
            raise ValueError('checker must return a JSON array')
        return result


class Publisher:
    def __init__(self, project, runtime, origin='http://127.0.0.1:8080', hold_files=()):
        self.project = Path(project).absolute()
        self.runtime = runtime
        self.origin = origin
        self.hold_files = [Path(path) for path in hold_files]
        self.project.mkdir(parents=True, exist_ok=True)
        self.generations = self.project / '.sb.gen'
        self.generations.mkdir(exist_ok=True)
        if self.generations.is_symlink() or not self.generations.is_dir():
            raise ValueError('unsafe generation directory')

    @contextlib.contextmanager
    def locks(self):
        with contextlib.ExitStack() as stack:
            for name in ('.site.lock', '.writer.lock'):
                fd = os.open(self.project / name, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                file = stack.enter_context(os.fdopen(fd, 'r+'))
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('unsafe lock')
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield

    def state(self):
        path = self.project / 'state.json'
        if not os.path.lexists(path):
            return {'committed': None, 'previous': None, 'pending': None, 'phase': 'idle',
                    'authorized': [], 'descriptors': {}, 'builders': {}, 'updated_at': None, 'release_id': None}
        if path.is_symlink() or not path.is_file():
            raise ValueError('unsafe state')
        state = parse(path.read_bytes())
        required = {'committed', 'previous', 'pending', 'phase', 'authorized', 'descriptors', 'updated_at'}
        if (not isinstance(state, dict) or not required.issubset(state)
                or set(state) - required - {'release_id', 'builders'} or state['phase'] not in PHASES):
            raise ValueError('invalid state')
        state.setdefault('release_id', None)
        state.setdefault('builders', {})
        if state['release_id'] is not None and (not isinstance(state['release_id'], str) or not state['release_id']):
            raise ValueError('invalid release id')
        if any(v is not None and (not isinstance(v, str) or not HEX.fullmatch(v)) for v in (state['committed'], state['previous'], state['pending'])):
            raise ValueError('invalid generation identity')
        auth, descriptors, builders = state['authorized'], state['descriptors'], state['builders']
        if (not isinstance(auth, list) or any(not isinstance(v, str) or not HEX.fullmatch(v) for v in auth)
                or len(set(auth)) != len(auth) or not isinstance(descriptors, dict)
                or any(not isinstance(k, str) or not HEX.fullmatch(k) or not isinstance(v, str)
                       or not re.fullmatch(r'[0-9a-f]{64}', v) for k, v in descriptors.items())
                or not isinstance(builders, dict)
                or any(not isinstance(k, str) or not HEX.fullmatch(k) or not isinstance(v, str)
                       or not re.fullmatch(r'[0-9a-f]{64}', v) for k, v in builders.items())
                or not set(auth).issubset(descriptors)):
            raise ValueError('invalid authorization state')
        return state

    def save(self, state, phase=None):
        if phase is not None:
            state['phase'] = phase
        state['updated_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        atomic(self.project / 'state.json', canonical(state) + b'\n')

    def switch(self, gen):
        pointer = self.project / ('.current-' + uuid.uuid4().hex)
        try:
            os.symlink('.sb.gen/' + gen, pointer)
            os.replace(pointer, self.project / 'current')
            sync_dir(self.project)
        finally:
            if os.path.lexists(pointer):
                pointer.unlink()

    def verify(self, state, gen):
        if not gen or gen not in state['authorized']:
            raise ValueError('generation is not authorized')
        root = self.generations / gen
        descriptor = root / 'descriptor.json'
        if descriptor.is_symlink() or not descriptor.is_file():
            raise ValueError('missing descriptor')
        data = descriptor.read_bytes()
        if hashlib.sha256(data).hexdigest() != state['descriptors'].get(gen):
            raise ValueError('descriptor hash mismatch')
        record = parse(data)
        if not isinstance(record, dict) or record != {'generation': gen, 'files': tree(root)}:
            raise ValueError('generation tree mismatch')
        manifest = parse((root / 'manifest.json').read_bytes())
        problems = sb_export.check(root / 'space', manifest)
        if problems:
            raise ValueError('export check failed: ' + '; '.join(problems))
        return root

    def stage(self, archive, release_id=None):
        with self.locks():
            hold = self.hold()
            if hold and hold != release_id:
                raise ValueError('release is held')
            if release_id is not None and (not isinstance(release_id, str) or not release_id):
                raise ValueError('invalid release id')
            state = self.state()
            if state['pending'] is not None or state['phase'] in {'switching', 'verifying'}:
                raise ValueError('transaction already pending')
            gen = uuid.uuid4().hex
            root = self.generations / gen
            root.mkdir(mode=0o700)
            state_write_started = False
            try:
                unpack(archive, root)
                manifest = parse((root / 'manifest.json').read_bytes())
                problems = sb_export.check(root / 'space', manifest)
                if problems:
                    raise ValueError('export check failed: ' + '; '.join(problems))
                web = root / 'web'
                if web.is_symlink() or not web.is_dir() or set(p.name for p in web.iterdir()) != sb_export.WEB_FILES:
                    raise ValueError('invalid web tree')
                if any(not p.is_file() or p.is_symlink() for p in web.iterdir()):
                    raise ValueError('invalid web files')
                for name in manifest:
                    quote_nginx(name)
                expected_redirects = sb_export._quartz_redirects(manifest)
                if (root / 'redirects.map.conf').read_text(encoding='utf-8') != expected_redirects:
                    raise ValueError('redirect map mismatch')
                (root / 'allow.map.conf').write_text(allow_map(manifest), encoding='utf-8')
                template = TEMPLATE.decode('utf-8')
                template = template.replace('/etc/nginx/sb-fs-allow.map.conf', quote_nginx(str(root / 'allow.map.conf')))
                template = template.replace('/etc/nginx/sb-redirects.map.conf', quote_nginx(str(root / 'redirects.map.conf')))
                static = root / 'static'
                static.mkdir()
                renderer = snapshot('static_reader', RENDERER)
                ui = snapshot('reader_ui', UI)
                renderer.render(root / 'space', static, sb_export, ui)
                (static / '404.html').write_text(ui.error_page(404), encoding='utf-8')
                template = template.replace('@STATIC@', quote_nginx(str(static)))
                template = template.replace('@SPACE@', quote_nginx(str(root / 'space') + '/'))
                template = template.replace('@WEB@', quote_nginx(str(web)))
                (root / 'nginx.conf').write_text(template, encoding='utf-8')
                descriptor = canonical({'generation': gen, 'files': tree(root)}) + b'\n'
                (root / 'descriptor.json').write_bytes(descriptor)
                sync_tree(root)
                sync_dir(self.generations)
                state['descriptors'][gen] = hashlib.sha256(descriptor).hexdigest()
                state['builders'][gen] = BUILDER
                state['authorized'].append(gen)
                state['pending'] = gen
                state['release_id'] = release_id
                self.verify(state, gen)
                state_write_started = True
                self.save(state, 'staged')
                return gen
            except Exception:
                if not state_write_started:
                    shutil.rmtree(root)
                    sync_dir(self.generations)
                raise

    def open_generation(self, state, gen):
        root = self.verify(state, gen)
        self.save(state, 'verifying')
        self.runtime.reload(root)
        failures = self.runtime.check(self.origin)
        if failures != []:
            raise ValueError('live verification failed: ' + repr(failures))

    def rollback(self, state):
        self.save(state, 'switching')
        self.runtime.close()
        old = state['committed']
        try:
            self.verify(state, old)
            self.open_generation(state, old)
            self.switch(old)
        except Exception:
            self.save(state, 'blog_closed')
            self.runtime.close()
            state['pending'] = None
            state['release_id'] = None
            self.save(state, 'blog_closed')
            return False
        state['pending'] = None
        state['release_id'] = None
        self.save(state, 'rolled_back')
        return True

    def activate(self):
        with self.locks():
            state = self.state()
            if state['phase'] != 'staged' or not state['pending']:
                raise ValueError('no staged generation')
            hold = self.hold()
            if hold and hold != state['release_id']:
                raise ValueError('release is held')
            candidate = state['pending']
            self.save(state, 'switching')
            commit_started = False
            try:
                self.runtime.close()
                self.open_generation(state, candidate)
                self.switch(candidate)
                state['previous'] = state['committed']
                state['committed'] = candidate
                state['pending'] = None
                state['release_id'] = None
                commit_started = True
                self.save(state, 'committed')
            except Exception:
                if commit_started:
                    self.runtime.close()
                else:
                    self.rollback(state)
                    try:
                        self.prune(state)
                    except Exception as exc:
                        print('generation pruning failed: ' + str(exc), file=sys.stderr)
                raise
            self.prune(state)
            return candidate

    def hold(self):
        """Release id of the active hold, or '' when publishing is open."""
        shared = None
        missing = False
        for path in self.hold_files:
            if not os.path.lexists(path):
                missing = True
                continue
            if missing:
                raise ValueError('release hold pair is in an invalid order')
            if path.is_symlink():
                raise ValueError('unsafe release hold')
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK)
            try:
                mode = os.fstat(fd).st_mode
                if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o400:
                    raise ValueError('unsafe release hold')
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    record = parse(stream.read())
            finally:
                os.close(fd)
            if (not isinstance(record, dict) or set(record) != {'schema', 'release_id', 'held_at', 'allow'}
                    or record['schema'] != 'knowledge-release-hold/1'
                    or not isinstance(record['release_id'], str)
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', record['release_id'])
                    or not isinstance(record['held_at'], str)
                    or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z', record['held_at'])
                    or not isinstance(record['allow'], list)
                    or any(not isinstance(item, str) or not re.fullmatch(r'[a-z][a-z-]*', item) for item in record['allow'])
                    or record['allow'] != sorted(set(record['allow']))):
                raise ValueError('invalid release hold')
            datetime.datetime.fromisoformat(record['held_at'][:-1] + '+00:00')
            expected = {'/home/ubuntu/quartz-site/.knowledge/release-hold.json': ['installer-stage', 'site-release'],
                        '/workspace/opt/knowledge/release-hold.json': ['crosswalk', 'installer-stage']}.get(str(path))
            if expected is not None and record['allow'] != expected:
                raise ValueError('release hold allow list does not match runtime')
            identity = (record['release_id'], record['held_at'])
            if shared is not None and identity != shared:
                raise ValueError('release hold pair mismatch')
            shared = identity
        return shared[0] if shared else ''

    def prune(self, state):
        keep = {state['committed'], state['previous'], state['pending']}
        try:
            state['authorized'] = [gen for gen in state['authorized'] if gen in keep]
            state['descriptors'] = {gen: digest for gen, digest in state['descriptors'].items() if gen in keep}
            state['builders'] = {gen: digest for gen, digest in state['builders'].items() if gen in keep}
            self.save(state)
        except OSError as exc:
            print('generation pruning failed: ' + str(exc), file=sys.stderr)
            return
        try:
            for path in self.generations.iterdir():
                if HEX.fullmatch(path.name) and path.name not in keep and not path.is_symlink() and path.is_dir():
                    try:
                        shutil.rmtree(path)
                    except OSError as exc:
                        print('generation pruning failed for ' + str(path) + ': ' + str(exc), file=sys.stderr)
            sync_dir(self.generations)
        except OSError as exc:
            print('generation pruning failed: ' + str(exc), file=sys.stderr)

    def restore_previous(self, source, target, release_id=None):
        """Operator inverse bound to explicit generations: move from `source` back to `target`.

        Idempotent: if `target` is already committed with `source` as previous (a retry after a lost reply), nothing
        changes. Otherwise `source` must be committed and `target` its previous, still authorized and intact; a failure
        closes the blog rather than serving anything else.
        """
        if not HEX.fullmatch(source or '') or not HEX.fullmatch(target or '') or source == target:
            raise ValueError('invalid restore generations')
        with self.locks():
            hold = self.hold()
            if hold and hold != release_id:
                raise ValueError('release is held')
            if release_id is not None and (not isinstance(release_id, str) or not release_id):
                raise ValueError('invalid release id')
            state = self.state()
            if state['committed'] == target and state['previous'] == source and state['phase'] == 'committed':
                return target
            if state['committed'] != source or state['previous'] != target:
                raise ValueError('restore does not match the committed and previous generations')
            if state['pending'] or state['phase'] not in {'committed', 'rolled_back'}:
                raise ValueError('a transaction is in progress; resolve it before restoring')
            self.verify(state, target)  # authorization, descriptor hash and tree before any traffic change
            self.save(state, 'switching')
            try:
                self.runtime.close()
                self.open_generation(state, target)
                self.switch(target)
            except Exception:
                state['pending'] = None
                state['release_id'] = None
                self.save(state, 'blog_closed')
                self.runtime.close()
                raise
            state['previous'], state['committed'] = state['committed'], target
            self.save(state, 'committed')
            self.prune(state)
            return target

    def withdraw(self, gen):
        if not HEX.fullmatch(gen):
            raise ValueError('invalid generation identity')
        with self.locks():
            state = self.state()
            if gen in state['authorized']:
                state['authorized'].remove(gen)
            close = gen == state['committed'] or gen == state['pending']
            if close:
                state['pending'] = None
                state['release_id'] = None
            self.save(state, 'blog_closed' if close else None)
            if close:
                self.runtime.close()

    def boot(self):
        with self.locks():
            state = self.state()
            state['pending'] = None
            state['release_id'] = None
            self.save(state, 'blog_closed')
            self.runtime.close()
            try:
                self.open_generation(state, state['committed'])
                self.switch(state['committed'])
                self.save(state, 'committed')
            except Exception:
                self.save(state, 'blog_closed')
                self.runtime.close()
                return False
            return True

    def ack(self, gen):
        if not HEX.fullmatch(gen):
            raise ValueError('invalid generation identity')
        with self.locks():
            state = self.state()
            if state['committed'] == gen:
                return 'ok'
            if state['pending'] == gen and state['phase'] in {'staged', 'switching', 'verifying'}:
                return 'pending'
            return 'unknown'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--hold-file', type=Path, action='append', required=True)
    parser.add_argument('--origin', default='http://127.0.0.1:8080')
    hooks = ('close', 'reload', 'check')
    for name in hooks:
        parser.add_argument('--' + name + '-command', help='executable and arguments, shell syntax without shell execution')
    sub = parser.add_subparsers(dest='action', required=True)
    stage = sub.add_parser('stage')
    stage.add_argument('tarball', type=Path)
    stage.add_argument('--release-id')
    sub.add_parser('activate')
    withdraw = sub.add_parser('withdraw')
    withdraw.add_argument('gen')
    sub.add_parser('boot')
    restore = sub.add_parser('restore-previous')
    restore.add_argument('source')
    restore.add_argument('target')
    restore.add_argument('--release-id')
    sub.add_parser('hold')
    ack = sub.add_parser('ack')
    ack.add_argument('gen')
    sub.add_parser('status')
    args = parser.parse_args()
    commands = {name: shlex.split(getattr(args, name + '_command') or '') for name in hooks}
    if args.action in {'activate', 'withdraw', 'boot', 'restore-previous'} and not all(commands.values()):
        parser.error('close, reload and check commands are required for activate, withdraw and boot')
    pub = Publisher(args.project, CommandRuntime(commands, args.origin), args.origin, args.hold_file)
    if args.action == 'stage':
        print(pub.stage(args.tarball, args.release_id))
    elif args.action == 'activate':
        print(pub.activate())
    elif args.action == 'withdraw':
        pub.withdraw(args.gen)
    elif args.action == 'hold':
        with pub.locks():
            print(pub.hold())
    elif args.action == 'restore-previous':
        print(pub.restore_previous(args.source, args.target, args.release_id))
    elif args.action == 'boot':
        if not pub.boot():
            raise ValueError('blog remains closed')
    elif args.action == 'ack':
        print(pub.ack(args.gen))
    else:
        with pub.locks():
            state = pub.state()
        state['builder'] = BUILDER
        state['serving'] = serving(pub.origin)
        print(json.dumps(state, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
