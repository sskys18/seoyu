#!/usr/bin/env python3
"""Private local execution evidence, with immutable declarations and explicit retry."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import uuid

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config.json'
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
HASH = re.compile(r'[0-9a-f]{64}\Z')
STATES = ('planned', 'running', 'succeeded', 'failed', 'interrupted')


class TrackingError(ValueError):
    pass


def configured_vault():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        binding = config.get('knowledge')
        value = binding.get('vault') if isinstance(binding, dict) else None
        if not isinstance(value, str) or not value:
            raise TrackingError('config.json must bind knowledge.vault')
        if value.startswith('$HOME/'):
            home = os.environ.get('HOME')
            if not home or not Path(home).is_absolute():
                raise TrackingError('HOME must be absolute for the configured vault binding')
            path = Path(home) / value[len('$HOME/'):]
        elif value.startswith('$SEOYU_ROOT/'):
            with open(os.environ['SEOYU_PROFILE'], encoding='utf-8') as stream:
                root = json.load(stream)['seoyu_root']
            path = Path(root) / value[len('$SEOYU_ROOT/'):]
        else:
            path = Path(value)
        if not path.is_absolute():
            raise TrackingError('config.json knowledge.vault must be absolute')
        return Path(os.path.abspath(path))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TrackingError('Unable to read the configured knowledge vault') from exc


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'Execution tracking refused: invalid CLI syntax.\n')


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise TrackingError('IDs must be 1-64 ASCII letters, digits, underscores or hyphens')
    return value


def now():
    return datetime.now(timezone.utc).isoformat()


def safe_path(path):
    path = Path(path).absolute()
    if '..' in path.parts:
        raise TrackingError('Path traversal refused')
    for component in (path, *path.parents):
        if component.is_symlink():
            raise TrackingError('Symbolic links refused')
    return path


def directory(path, create=False, private=False):
    path = safe_path(path)
    if create and not path.exists():
        directory(path.parent, create=True)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    if not path.is_dir():
        raise TrackingError('Missing or invalid evidence directory')
    safe_path(path)
    if private and path.stat().st_mode & 0o077:
        raise TrackingError('Evidence directory is not private')
    return path


def open_private(path, flags):
    path = safe_path(path)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise TrackingError('Evidence must be a regular file')
    if os.fstat(fd).st_mode & 0o077:
        os.close(fd)
        raise TrackingError('Evidence file is not private')
    return fd


def read_json(path):
    try:
        with os.fdopen(open_private(path, os.O_RDONLY), 'r', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TrackingError('Missing or corrupt JSON evidence') from exc


def atomic_json(path, value):
    atomic_data(path, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8'))


def atomic_data(path, data):
    path = safe_path(path)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        with os.fdopen(open_private(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        safe_path(path)
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def digest(path):
    hasher = hashlib.sha256()
    with os.fdopen(open_private(path, os.O_RDONLY), 'rb') as stream:
        for block in iter(lambda: stream.read(65536), b''):
            hasher.update(block)
    return hasher.hexdigest()


class Runner:
    """root is the runs directory; evidence_base controls portable relative refs."""
    def __init__(self, root=None, evidence_base=None):
        default_root = root is None
        vault = configured_vault() if default_root else None
        self.root = safe_path(
            vault / '.gjc/evidence/daily-runs' if default_root else root
        )
        base = evidence_base if evidence_base is not None else (vault if default_root else self.root)
        self.base = safe_path(base)
        if not self.root.is_relative_to(self.base):
            raise TrackingError('Runs root must be confined to evidence base')

    def ref(self, path):
        return {'path': safe_path(path).relative_to(self.base).as_posix(), 'sha256': digest(path)}

    def run_path(self, run_id):
        return self.root / identifier(run_id)

    def init(self, run_id, steps):
        identifier(run_id)
        if not steps or len(set(steps)) != len(steps):
            raise TrackingError('Declare nonempty unique ordered steps')
        for step in steps:
            identifier(step)
        directory(self.root, create=True, private=True)
        path = safe_path(self.run_path(run_id))
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise TrackingError('Run already exists; declarations are immutable') from exc
        for step in steps:
            (path / step).mkdir(mode=0o700)
        atomic_json(path / 'declaration.json', {'schema': 'daily.run.v1', 'run_id': run_id, 'steps': list(steps)})
        return self.status(run_id)

    def declaration(self, run_id):
        directory(self.root, private=True)
        path = directory(self.run_path(run_id), private=True)
        value = read_json(path / 'declaration.json')
        if not isinstance(value, dict) or set(value) != {'schema', 'run_id', 'steps'} or value['schema'] != 'daily.run.v1' or value['run_id'] != run_id:
            raise TrackingError('Invalid run declaration')
        steps = value['steps']
        if not isinstance(steps, list) or not steps or any(not isinstance(s, str) for s in steps) or len(set(steps)) != len(steps):
            raise TrackingError('Invalid declared steps')
        for step in steps:
            identifier(step)
            directory(path / step, private=True)
        if {p.name for p in path.iterdir()} != {'declaration.json', *steps}:
            raise TrackingError('Unexpected run evidence')
        return value

    def receipts(self, run_id, step):
        path = directory(self.run_path(run_id) / identifier(step), private=True)
        attempts = []
        for entry in path.iterdir():
            safe_path(entry)
            if entry.name == 'lock.json' or re.fullmatch(r'\.attempt-[1-9][0-9]*\.json\.[0-9a-f]{32}', entry.name):
                continue
            match = re.fullmatch(r'attempt-([1-9][0-9]*)\.(json|stdout|stderr)', entry.name)
            if not match:
                raise TrackingError('Unexpected step evidence')
            if match[2] == 'json':
                attempts.append(int(match[1]))
        attempts.sort()
        if attempts != list(range(1, len(attempts) + 1)):
            raise TrackingError('Attempt history is not contiguous')
        values = []
        for attempt in attempts:
            receipt = read_json(path / f'attempt-{attempt}.json')
            self.validate_receipt(receipt, run_id, step, attempt)
            if values and values[-1]['status'] not in ('failed', 'interrupted'):
                raise TrackingError('Invalid retry history')
            values.append(receipt)
        # Files prepared before the start receipt are allowed only under an owned lock.
        extra = {p.name for p in path.iterdir() if re.fullmatch(r'attempt-[1-9][0-9]*\.(stdout|stderr)', p.name)} - {f'attempt-{a}.{kind}' for a in attempts for kind in ('stdout', 'stderr')}
        if extra:
            next_attempt = len(attempts) + 1
            if (path / f'attempt-{next_attempt}.json').exists():
                return self.receipts(run_id, step)
            preparing = False
            expected = {f'attempt-{next_attempt}.{kind}' for kind in ('stdout', 'stderr')}
            if extra <= expected and (not values or values[-1]['status'] in ('failed', 'interrupted')):
                probe = open_private(path / 'lock.json', os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        preparing = True
                finally:
                    os.close(probe)
            if not preparing:
                if (path / f'attempt-{next_attempt}.json').exists():
                    return self.receipts(run_id, step)
                raise TrackingError('Logs without a start receipt; manual inspection required')
            for name in extra:
                digest(path / name)
        return values

    def validate_receipt(self, value, run_id, step, attempt):
        fields = {'schema', 'run_id', 'step', 'attempt', 'status', 'exit_code', 'started_at', 'finished_at', 'command_sha256', 'stdout', 'stderr', 'executable'}
        if not isinstance(value, dict) or set(value) != fields:
            raise TrackingError('Invalid receipt fields')
        if value['schema'] != 'daily.step.v1' or value['run_id'] != run_id or value['step'] != step or type(value['attempt']) is not int or value['attempt'] != attempt:
            raise TrackingError('Receipt identity mismatch')
        state = value['status']
        if state not in STATES[1:] or not isinstance(value['command_sha256'], str) or not HASH.fullmatch(value['command_sha256']):
            raise TrackingError('Invalid receipt status or command hash')
        executable = value['executable']
        if not isinstance(executable, str) or not executable or Path(executable).name != executable or any(ord(c) < 32 for c in executable):
            raise TrackingError('Invalid executable basename')
        try:
            started = datetime.fromisoformat(value['started_at'])
            if started.tzinfo is None:
                raise ValueError()
            if state != 'running':
                finished = datetime.fromisoformat(value['finished_at'])
                if finished.tzinfo is None or finished < started:
                    raise ValueError()
        except (TypeError, ValueError):
            raise TrackingError('Invalid receipt timestamps') from None
        code = value['exit_code']
        if state in ('running', 'interrupted'):
            if code is not None or (state == 'running' and value['finished_at'] is not None):
                raise TrackingError('Invalid unfinished exit code')
        elif type(code) is not int or (state == 'succeeded' and code != 0) or (state == 'failed' and code == 0):
            raise TrackingError('Invalid terminal exit code')
        for kind in ('stdout', 'stderr'):
            ref = value[kind]
            expected = (self.run_path(run_id) / step / f'attempt-{attempt}.{kind}').relative_to(self.base).as_posix()
            if not isinstance(ref, dict) or set(ref) != {'path', 'sha256'} or ref['path'] != expected or not isinstance(ref['sha256'], str) or not HASH.fullmatch(ref['sha256']):
                raise TrackingError('Invalid evidence reference')
            current = digest(self.base / ref['path'])
            if state != 'running' and current != ref['sha256']:
                raise TrackingError('Evidence hash mismatch')

    def status(self, run_id):
        declaration = self.declaration(run_id)
        rows = []
        counts = Counter({state: 0 for state in STATES})
        retries = 0
        for step in declaration['steps']:
            history = self.receipts(run_id, step)
            state = history[-1]['status'] if history else 'planned'
            counts[state] += 1
            retries += max(0, len(history) - 1)
            rows.append({'step': step, 'status': state, 'attempt': len(history), 'retries': max(0, len(history) - 1),
                         'receipts': [dict(receipt, receipt_ref=self.ref(self.run_path(run_id) / step / f"attempt-{receipt['attempt']}.json")) for receipt in history]})
        return {'run_id': run_id, 'declared_steps': len(rows), 'totals': dict(counts), 'retry_count': retries, 'steps': rows}

    def report(self, run_id):
        summary = self.status(run_id)
        lines = ['# Daily execution: ' + run_id, '',
                 f"Succeeded: {summary['totals']['succeeded']}/{summary['declared_steps']}; retries: {summary['retry_count']}.", '',
                 'A succeeded step proves exit code 0 and matching evidence, not product completion or message delivery.', '',
                 '| Step | Status | Attempts | Started | Finished | Exit |',
                 '| --- | --- | --- | --- | --- | --- |']
        for row in summary['steps']:
            receipt = row['receipts'][-1] if row['receipts'] else {}
            lines.append(f"| {row['step']} | {row['status']} | {row['attempt']} | {receipt.get('started_at') or '-'} | {receipt.get('finished_at') or '-'} | {receipt.get('exit_code') if receipt.get('exit_code') is not None else '-'} |")
        lines += ['', '## Evidence', '']
        for row in summary['steps']:
            for receipt in row['receipts']:
                ref = receipt['receipt_ref']
                lines.append(f"- {row['step']} attempt {receipt['attempt']}: `{ref['path']}` (SHA256 `{ref['sha256']}`)")
        payload = ('\n'.join(lines) + '\n').encode('utf-8')
        data = payload + f"\n<!-- daily-execution-sha256:{hashlib.sha256(payload).hexdigest()} -->\n".encode()
        folder = directory(self.base / '.gjc' / 'evidence' / 'daily-runs', create=True, private=True)
        path = safe_path(folder / (identifier(run_id) + '.md'))
        previous = None
        if path.exists():
            with os.fdopen(open_private(path, os.O_RDONLY), 'rb') as stream:
                previous = stream.read()
            marker = re.search(rb'\n<!-- daily-execution-sha256:([0-9a-f]{64}) -->\n\Z', previous)
            if not marker or hashlib.sha256(previous[:marker.start()]).hexdigest().encode() != marker[1]:
                raise TrackingError('User-edited or unmanaged execution report refused')
        if previous != data:
            if path.exists():
                with os.fdopen(open_private(path, os.O_RDONLY), 'rb') as stream:
                    if stream.read() != previous:
                        raise TrackingError('Execution report changed during rendering')
            atomic_data(path, data)
        return dict(self.ref(path), written=previous != data, totals=summary['totals'], declared_steps=summary['declared_steps'])

    def acquire(self, run_id, step):
        path = self.run_path(run_id) / step / 'lock.json'
        fd = open_private(path, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise TrackingError('Step lock is live') from None
            raise
        try:
            data = os.read(fd, 16384)
            owner = json.loads(data) if data else None
            if owner is not None:
                if not isinstance(owner, dict) or set(owner) != {'host', 'pid'} or not isinstance(owner['host'], str) or type(owner['pid']) is not int or not 0 < owner['pid'] <= 2147483647:
                    raise TrackingError('Corrupt lock owner')
                if owner['host'] != socket.gethostname():
                    raise TrackingError('Foreign-host lock refused')
                if self.alive(owner['pid']):
                    raise TrackingError('Live owner lock refused')
            return fd, owner
        except TrackingError:
            os.close(fd)
            raise
        except (ValueError, OSError):
            os.close(fd)
            raise TrackingError('Invalid or unavailable lock owner') from None

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def owner(fd, value):
        data = json.dumps(value, sort_keys=True).encode('utf-8')
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, data)
        os.fsync(fd)

    def run(self, run_id, step, command, retry=False):
        declaration = self.declaration(run_id)
        if step not in declaration['steps']:
            raise TrackingError('Step was not declared')
        if not command or any(not isinstance(arg, str) or '\x00' in arg for arg in command):
            raise TrackingError('A valid command argument vector is required')
        executable = Path(command[0]).name
        if not executable or any(ord(c) < 32 for c in executable):
            raise TrackingError('Invalid executable basename')
        fd, prior_owner = self.acquire(run_id, step)
        clear = False
        try:
            history = self.receipts(run_id, step)
            if history:
                state = history[-1]['status']
                if state in ('running', 'succeeded'):
                    raise TrackingError('Running or succeeded step cannot reenter; recover or use a new run')
                if not retry:
                    raise TrackingError('Failed/interrupted step requires explicit --retry')
            elif retry:
                raise TrackingError('Cannot retry a planned step')
            if prior_owner is not None:
                raise TrackingError('Stale lock requires recover before execution')
            self.owner(fd, {'host': socket.gethostname(), 'pid': os.getpid()})
            attempt = len(history) + 1
            path = self.run_path(run_id) / step
            logs = {}
            try:
                for kind in ('stdout', 'stderr'):
                    logs[kind] = os.fdopen(open_private(path / f'attempt-{attempt}.{kind}', os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb')
                receipt = {'schema': 'daily.step.v1', 'run_id': run_id, 'step': step, 'attempt': attempt, 'status': 'running', 'exit_code': None,
                           'started_at': now(), 'finished_at': None, 'command_sha256': hashlib.sha256(json.dumps(list(command), ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest(),
                           'executable': executable, 'stdout': self.ref(path / f'attempt-{attempt}.stdout'), 'stderr': self.ref(path / f'attempt-{attempt}.stderr')}
                receipt_path = path / f'attempt-{attempt}.json'
                atomic_json(receipt_path, receipt)
                try:
                    # The child retains the lock if the worker dies before wait returns.
                    child = subprocess.Popen(command, stdout=logs['stdout'], stderr=logs['stderr'], shell=False, pass_fds=(fd,))
                    code = child.wait()
                except OSError:
                    logs['stderr'].write(b'Local process spawn failed.\n')
                    code = 127
            finally:
                for stream in logs.values():
                    stream.flush()
                    os.fsync(stream.fileno())
                    stream.close()
            receipt.update(status='succeeded' if code == 0 else 'failed', exit_code=code, finished_at=now(),
                           stdout=self.ref(path / f'attempt-{attempt}.stdout'), stderr=self.ref(path / f'attempt-{attempt}.stderr'))
            atomic_json(receipt_path, receipt)
            clear = True
            return code
        finally:
            if clear:
                self.owner(fd, None)
            os.close(fd)

    def recover(self, run_id):
        declaration = self.declaration(run_id)
        # Validate all evidence before touching any step.
        histories = {step: self.receipts(run_id, step) for step in declaration['steps']}
        for step in declaration['steps']:
            lock = self.run_path(run_id) / step / 'lock.json'
            history = histories[step]
            if not lock.exists():
                if history and history[-1]['status'] == 'running':
                    raise TrackingError('Running receipt has no owner lock')
                continue
            fd, owner = self.acquire(run_id, step)
            try:
                # Re-read after locking, since an independent worker may have finished.
                history = self.receipts(run_id, step)
                if history and history[-1]['status'] == 'running':
                    if owner is None:
                        raise TrackingError('Running receipt has no provably dead owner')
                    receipt = history[-1]
                    path = self.run_path(run_id) / step
                    receipt.update(status='interrupted', finished_at=now(),
                                   stdout=self.ref(path / f"attempt-{receipt['attempt']}.stdout"), stderr=self.ref(path / f"attempt-{receipt['attempt']}.stderr"))
                    atomic_json(path / f"attempt-{receipt['attempt']}.json", receipt)
                self.owner(fd, None)
            finally:
                os.close(fd)
        return self.status(run_id)


def main(argv=None):
    parser = PrivateParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('init', 'run', 'recover', 'status', 'report'):
        sub = commands.add_parser(action)
        sub.add_argument('--run-id', required=True)
        if action == 'init':
            sub.add_argument('--steps', nargs='+', required=True)
        if action == 'run':
            sub.add_argument('--step', required=True)
            sub.add_argument('--retry', action='store_true')
            sub.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        runner = Runner()
        if args.action == 'init':
            result = runner.init(args.run_id, args.steps)
        elif args.action == 'run':
            if not args.command or args.command[0] != '--':
                raise TrackingError('Separate the command with --')
            code = runner.run(args.run_id, args.step, args.command[1:], retry=args.retry)
            print(json.dumps(runner.status(args.run_id), ensure_ascii=False, sort_keys=True))
            return code if code >= 0 else 128 - code
        else:
            result = getattr(runner, args.action)(args.run_id)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except TrackingError as exc:
        print('Execution tracking refused: ' + str(exc), file=sys.stderr)
        return 2
    except OSError:
        print('Execution tracking refused: filesystem operation failed; inspect private evidence.', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
