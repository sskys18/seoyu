# Runtime and release inputs

Covers: packages/**
Covers: scripts/**

The gateway owns the local database and memory queue. The broker alone owns its model profile. Each adapter needs its own lease; never run the prior and replacement consumers for the same account. Do not start a new gateway to discover the installed schema. Compare offline schema evidence before a cutover. A newer schema cannot be undone by moving the executable symlink.

The CLI provisions the engine from the embedded lock. The release package declares the engine version. A failed or indeterminate broker restart requires inspecting both the service and pin before retry. A successful service-manager command alone is not a readiness receipt.

Run `bun test --isolate packages` so adapter reconnect timers cannot reach other test files. Run `bun run tsc --noEmit` and `bun run build` separately. Compilation and local ad-hoc signing do not authorize a public release. Never run publishing scripts with credentials during review.

The migration baseline checks the reviewed engine version and package integrity against the embedded CLI lock (`packages/cli/src/gjc.lock.txt`); the gateway is this checkout, bound by `releaseSha`. It separately requires the SHA-256 of the observed executable. Package integrity is not an executable hash. Matching evidence does not prove the processes are running.

The existing authenticated Telegram ingress can pass a parsed Bot API update and the configured numeric bot ID to `TelegramApprovalInbox.decideUpdate`. Never take the expected bot ID from the update. This method records a local decision only. The ingress owns authentication, callback acknowledgement and offset tracking; do not start another poller.
