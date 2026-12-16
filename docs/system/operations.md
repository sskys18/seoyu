# Operations and verification

Covers: ops/**
Covers: config/profile.schema.json
Covers: tests/**

## Offline evidence checks

Run `python -m ops.parity_report --private-root "$P" --evidence-root "$E" --results "$RESULTS"` with independent results bound to the G0 release, profile and inventory digests. The producer requires both proof directions for every row. It does not run workloads or authorize activation.

`ops.recovery_stream.encrypt_stream` takes an already sealed stream. It does not establish a consistent snapshot or prove decryption. Validate the restored state separately and use `ops.rollback_check.validate_rollback_pair` for before- and after-release drills. Keep uncertain outcomes blocked.

Verify the source-only release envelope offline with `python -m ops.release_verify --manifest "$MANIFEST" --signature "$SIGNATURE" --artifacts-dir "$ARTIFACTS" --trusted-public-key "$PIN" --source-commit "$COMMIT"`. The `seoyu-release/2` manifest covers exactly one artifact, `source.tar`; the signature uses the `seoyu-release` SSH namespace. Obtain the trusted Ed25519 pin and expected commit independently. This verifies the signed manifest, commit binding, and archive digest without extracting or executing the archive; it does not by itself prove source correspondence.

Check archive correspondence separately with `python -m ops.source_archive --archive "$ARTIFACTS/source.tar" --repository "$CLEAN_CHECKOUT" --source-commit "$COMMIT"`. The checkout must be clean and at the independently trusted commit. The verifier inspects the archive without extracting it and compares its exact tree contents and modes with that commit. Neither check establishes runtime behavior, deployment, or upstream installation.

`ops.observation.evaluate_observation` checks passive evidence for each cutover phase. Synthetic fixtures are not operational observations. Never create test traffic to fill an empty interval.

Use a clean checkout and locked Python environment. `python -m ops.profile_check --profile-root "$PRIVATE_ROOT" --host oci` verifies the selected target without installing anything; validate Mac separately. Keep the root outside every checkout, directories private to the owner, and files mode 0600 or stricter. Never put credentials or executable commands into a profile. A profile's release is an exact Git commit, target digests are SHA-256 over file bytes, and module inventory references are unique and include disabled entries. A disabled dependency cannot satisfy an enabled module.

CI runs `ops/test.sh` from the source root. It installs the locked Python test environment, runs the Python, Node, and Bun integration suites with local fixtures, and checks the system-document catalog for `ops`, `config`, `workspace`, `tests`, `mac`, `oci`, and `site`. This is source-level verification, not a live account, provider, or deployment check. The separate `python -m ops.upstreams` metadata check needs network access and does not install upstreams.

Inspect schema and restore evidence only on isolated, closed copies. A schema mismatch, unresolved activation state, or missing per-row proof blocks handoff. Do not alter a database or enable a job to satisfy a check.

`python -m ops.render --profile-root "$PRIVATE_ROOT" --host mac` creates a new private generation, not an activation. Validate the chosen host separately. Check the exact G0 inventory bytes against the release and profile digests before accepting G2. A due slot requires the current trigger, timezone, enabled state and dependencies. Never run a catch-up batch after an outage.

For launchd, systemd services and timers, bind `activationDigest` to the SHA-256 of the exact UTF-8 inventory trigger, a single zero byte, then the UTF-8 timezone. A timer-activated service identifies its timer in both `activatedBy` and `requires`; a static service is not an independently enabled consumer. For monitor bindings, hash the lowercase UUID to obtain the inventory suffix. The OCI projection explicitly disables memory monitor seeding.
