# Runtime and dependency boundary

Covers: config/upstreams.json

Seoyu's checked-in application functions are source-level utilities for workspace automation, Mac operations, OCI workflows, and static site output. They run only when explicitly invoked with caller-supplied state, credentials, and permissions; checking out the source does not activate a provider, account, schedule, or service. This repository does not provide prebuilt application executables.

Optional upstream dependencies are pinned in `config/upstreams.json`: `gajae-way` is identified by version and commit, and `gajae-code` by version and package integrity. They are separate projects, not vendored or installed by this source tree. `python -m ops.upstreams` checks pinned upstream release metadata and can report latest metadata; it needs network access but never installs or executes either project.

The migration baseline checks the reviewed gateway version and commit and the engine version and package integrity against those pins. It separately requires the SHA-256 of the observed executable. Package integrity is not an executable hash. Matching evidence does not prove the processes are running.

The existing authenticated Telegram ingress can pass a parsed Bot API update and the configured numeric bot ID to `TelegramApprovalInbox.decideUpdate`. Never take the expected bot ID from the update. This method records a local decision only. The ingress owns authentication, callback acknowledgement and offset tracking; do not start another poller.
