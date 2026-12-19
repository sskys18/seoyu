# Deployment evidence

Covers: ops/**

## Offline evidence checks

Run `python -m ops.parity_report --private-root "$P" --evidence-root "$E" --results "$RESULTS"` with independent results bound to the G0 release, profile and inventory digests. The producer requires both proof directions for every row. It does not run workloads or authorize activation.

`ops.recovery_stream.encrypt_stream` takes an already sealed binary stream. It does not establish a consistent snapshot or prove decryption. Validate the restored state separately and use `ops.rollback_check.validate_rollback_pair` for before- and after-release drills. Keep uncertain outcomes blocked.

Verify downloaded bytes offline with `python -m ops.release_verify --manifest "$MANIFEST" --signature "$SIGNATURE" --artifacts-dir "$ARTIFACTS" --trusted-public-key "$PIN" --source-commit "$COMMIT" --platform "$PLATFORM"`. Obtain the Ed25519 pin and expected commit independently of the download. The artifact directory must contain only the six binaries and `source.tar`. Use the `seoyu-release` SSH signature namespace. A verified digest does not establish source correspondence by itself.

`ops.observation.evaluate_observation` checks passive evidence for each cutover phase. Synthetic fixtures are not operational observations. Never create test traffic to fill an empty interval.
Covers: config/**
Covers: tests/**

Use a clean checkout and locked Python environment. `python -m ops.profile_check --profile-root "$PRIVATE_ROOT" --host oci` verifies the selected target without installing anything. Validate Mac separately. Keep the root outside every checkout, directories private to the owner, files mode 0600 or stricter. Never put a credential or executable command into a profile. The top-level release is the exact Git commit. Each target digest is SHA-256 over its file bytes. Module inventory references are unique and include disabled entries. A disabled dependency cannot satisfy an enabled module.

Run `python -m pytest -q tests` for synthetic verification. Inspect schema and restore evidence only on isolated, closed copies. A schema mismatch, missing broker authority, unresolved activation state, or missing per-row proof blocks handoff. Do not alter a database or enable a job to satisfy a check.

Run `ops/test.sh` from the source root for the locked integration suites and catalog check. For a private review use a separate private root and `--private`; never include its data in a public build. Pass changed paths explicitly to enforce document changes.

`python -m ops.render --profile-root "$PRIVATE_ROOT" --host mac` creates a new private generation, not an activation. Validate the chosen host separately. Check the exact G0 inventory bytes against the release and profile digests before accepting G2. A due slot requires the current trigger, timezone, enabled state and dependencies. Never run a catch-up batch after an outage.

For launchd, systemd services and timers, bind `activationDigest` to the SHA-256 of the exact UTF-8 inventory trigger, a single zero byte, then the UTF-8 timezone. A timer-activated service identifies its timer in both `activatedBy` and `requires`; a static service is not an independently enabled consumer. For monitor bindings, hash the lowercase UUID to obtain the inventory suffix. The OCI projection explicitly disables memory monitor seeding.
