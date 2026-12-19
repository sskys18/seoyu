# Local daily execution tracking

This lane records local commands, not project completeness. It does not run collectors, refresh projects, send alerts, retry automatically, or change daily-note completion. A succeeded receipt proves only that the named local command exited zero and its recorded logs match their hashes. It does not prove product correctness, deployment, or external delivery.

## CLI

The CLI has no root override. Its fixed runs directory is `<vault>/.gjc/evidence/daily-runs`. Run and step IDs must match `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`. Steps are a nonempty, unique, immutable ordered declaration. Use a fresh run ID for a changed declaration or a completed step.

```sh
PYTHON=$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python
"$PYTHON" "$HOME/.gjc/agent/skills/daily/scripts/track_execution.py" init --run-id daily-261014 --steps capture render
"$PYTHON" "$HOME/.gjc/agent/skills/daily/scripts/track_execution.py" run --run-id daily-261014 --step capture -- "$PYTHON" -c 'print("local evidence")'
"$PYTHON" "$HOME/.gjc/agent/skills/daily/scripts/track_execution.py" status --run-id daily-261014
"$PYTHON" "$HOME/.gjc/agent/skills/daily/scripts/track_execution.py" recover --run-id daily-261014
```

A command is an argument vector after `--`, never a shell string. Shell operators, expansions, and pipelines are not interpreted by the runner. The working directory and environment are inherited. There is no timeout, stdin replacement, environment sanitization, output-size cap, or network sandbox. The runner itself performs no network delivery, but explicitly supplied commands can have their own side effects. Use bounded, noninteractive commands. Do not supply a shell or background/daemonizing command when reliable process-lifetime tracking is needed.

The `run` CLI propagates a normal child exit code. Signal deaths are recorded with the negative subprocess return code, and exposed as `128 + signal` by the CLI. Spawn failure records a failed receipt with exit code 127 and a fixed private diagnostic, not the exception or raw command. Tracking refusal exits 2. Receipts distinguish these cases even where process exit codes overlap.

### Explicit retry

Only failed or interrupted steps accept `--retry`:

```sh
PYTHON=$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python
"$PYTHON" "$HOME/.gjc/agent/skills/daily/scripts/track_execution.py" run --run-id daily-261014 --step capture --retry -- "$PYTHON" -c 'print("explicit second attempt")'
```

The retry may use a different command; its own command hash documents that difference. It appends attempt 2, preserving attempt 1 and its logs. Planned steps reject `--retry`; failed/interrupted steps reject ordinary reentry; running steps reject execution until recovery; succeeded steps reject both forms. There is no automatic retry and recovery never executes commands.

## Python API for isolated fixtures

Load `scripts/track_execution.py` using `importlib.util`, following the daily test conventions. `Runner(root, evidence_base=None)` accepts a runs directory for tests. With a custom root, the default evidence base is that root; an explicitly supplied base must contain the runs root. The CLI always uses the fixed Vault root and Vault-relative refs.

```python
runner = module.Runner(skill_tests_scratch / 'runs', skill_tests_scratch)
runner.init('example', ['capture', 'render'])
exit_code = runner.run('example', 'capture', ['$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python', '-c', 'print("evidence")'])
summary = runner.status('example')
runner.recover('example')
# Only after an actual failure/interruption:
# runner.run('example', 'capture', command, retry=True)
```

The public methods return JSON-compatible summaries except `run`, which returns the subprocess return code. Invalid IDs, evidence, ownership, or state raise `TrackingError`; underlying filesystem failures may raise `OSError`. Test fixtures belong only under `daily/tests/.scratch` or the Vault evidence directory, never temporary system directories. No foreign repository binding is involved.

## Receipt and evidence contract

Layout under each run:

- `declaration.json`: `daily.run.v1`, run ID and ordered step IDs. No mutable global status manifest.
- `<step>/lock.json`: private persistent per-step advisory lock inode and owner metadata, `{host, pid}` while owned and `null` after clean completion.
- `<step>/attempt-N.json`: `daily.step.v1` receipt, initially running, atomically replaced by its final state.
- `<step>/attempt-N.stdout` and `.stderr`: private raw binary logs, never copied to summaries.

Each receipt contains `schema`, `run_id`, `step`, `attempt`, `status`, `exit_code`, `started_at`, `finished_at`, `command_sha256`, `stdout`, `stderr`, and `executable` (basename only). Both stream fields have exactly `{path, sha256}`. Default CLI paths are Vault-relative. Command hashes are SHA-256 of UTF-8 compact JSON argv with `ensure_ascii=False` and separators `(',', ':')`. The argv itself is never persisted or printed. UTC timestamps include explicit offsets and represent local host wall-clock observations, not authenticated event time.

Running receipts have null exit code and finish time. Their stream hashes describe the initial empty files, not continuously changing live logs. Running status verifies confined regular private log files but does not demand equality to those initial hashes. Final succeeded, failed, and interrupted receipts validate exact current log hashes; succeeded requires exit code 0, failed requires a nonzero integer, interrupted retains a null exit code. A start receipt is written and fsynced before actual `Popen`. Logs are fsynced and closed before final receipt replacement. New evidence directories are 0700 and files are 0600; nonprivate run/step directories or evidence files are refused, not silently chmodded. Existing ancestor directories such as the Vault are not modified.

Status reports declared-step denominator, all five totals (planned, running, succeeded, failed, interrupted), total and per-step retry counts, complete attempt receipts, and receipt-file refs/hashes. Only status, IDs, timestamps, codes, evidence refs/hashes and executable basenames are exposed. It never emits argv, log contents, or spawn exception details. Summaries are per-step observations, not a globally atomic snapshot. A receipt ref may describe a newer atomic version if a running receipt finishes during the read; use the actual referenced terminal receipt and independently validate its evidence before project verification. A live lock may briefly have prepared logs before the start receipt; that step is still planned until its receipt is visible.

## Locks and recovery

Separate per-step `flock` locks allow independent declared steps to execute concurrently, with no racing global status update. The subprocess inherits the lock FD: after worker death, recovery still refuses while a surviving direct child holds that lock. A dead worker leaves its receipt running; no success or failure is inferred from process disappearance.

`recover` acquires each available step lock and requires any non-null owner to have the same `socket.gethostname()` and a positive PID proven absent by `os.kill(pid, 0)`. A live PID, permission-denied PID, live advisory lock, foreign hostname, corrupt owner, or ownerless running receipt is refused. Only a running receipt with a provably dead same-host owner is atomically finalized as interrupted with its current log hashes. Dead stale owners on terminal/planned steps are cleared without inventing an attempt. Recovery is per-step and may have finalized an earlier dead step before encountering a later refused lock; it is not an all-or-nothing transaction.

PID reuse, zombies, or hostname changes can conservatively block recovery. Hostnames are not cryptographic machine identities. Do not use this runner on shared/network filesystems or move runs across hosts. A crash during initialization, owner metadata writing, or log preparation before the start receipt can leave incomplete/corrupt setup evidence; this is refused for manual inspection rather than guessed, deleted, or retried. These pre-start failures cannot have executed the child command. Atomic-replacement remnants are private and are not counted as receipts. Disk failure can leave a running receipt even after the child has exited; recovery must still prove owner death.

Path traversal and symlink components are refused, evidence refs must exactly match their declared run/step/attempt files, and file opens use `O_NOFOLLOW`. This is a trusted local-owner boundary, not a defense against a malicious process concurrently replacing parent directories, mutating private files, or stripping inherited FDs. Do not daemonize children; descendants that intentionally close the inherited lock cannot be lifetime-verified. Raw private logs may contain secrets and should not be pasted into shared notes or sent externally. Command hashes can permit offline guessing of predictable arguments.

## Human-readable view boundary

`track_execution.py report --run-id <id>` writes the human-readable view to `<vault>/.gjc/evidence/daily-runs/<id>.md`, next to the run's receipts. It is private run evidence, not a vault note: it is never written under `Daily/Runs/`, never staged or committed, and needs no Core writer. It refuses to overwrite a report whose managed hash marker no longer matches. A report is a process view, not a guarded receipt or proof of completion.

Interactive tracking never sends messages. For an automated morning report, only the existing `auto_daily.sh` wrapper delivers the bounded `summary.txt`; the tracking runner does not send or relay it.

## Focused tests

The execution tests exercise real subprocess success/failure, private logs, declared denominators, explicit retry, live/dead/foreign-owner locks, process death and interruption, corrupted evidence, path confinement, separate concurrent steps, report idempotency and manual-edit preservation. Test fixtures stay under the skill's tests/.scratch directory. Parent verification results are stored in the owning vault's `.gjc/evidence/daily-tracking-261014/`, not inferred from this documentation.

The implementation uses stdlib POSIX primitives on this macOS workstation. No Claude/Codex hook, Jev API, automatic Git operation, server relay or notification sender is installed.
