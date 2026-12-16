# Runtime and dependency boundary

Covers: config/upstreams.json

Seoyu's checked-in application functions are source-level utilities for workspace automation, Mac operations, OCI workflows, and static site output. They run only when explicitly invoked with caller-supplied state, credentials, and permissions; checking out the source does not activate a provider, account, schedule, or service. This repository does not provide prebuilt application executables.

Optional upstream dependencies are pinned in `config/upstreams.json`: `gajae-way` is identified by version and commit, and `gajae-code` by version and package integrity. They are separate projects, not vendored or installed by this source tree. `python -m ops.upstreams` checks pinned upstream release metadata and can report latest metadata; it needs network access but never installs or executes either project.

This is the complete dependency boundary. No gateway or engine behavior, setup procedure, or readiness guarantee is specified here. A valid pin proves only that the metadata matches the configured reference, not that an upstream is installed, authenticated, running, or usable.
