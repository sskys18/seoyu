# Runtime and release inputs

Covers: packages/**
Covers: scripts/**

The gateway owns the local database and memory queue. The broker alone owns its model profile. Each adapter needs its own lease; never run the prior and replacement consumers for the same account. Do not start a new gateway to discover the installed schema. Compare offline schema evidence before a cutover. A newer schema cannot be undone by moving the executable symlink.

The CLI provisions the engine from the embedded lock. The release package declares the engine version. A failed or indeterminate broker restart requires inspecting both the service and pin before retry. A successful service-manager command alone is not a readiness receipt.

Run `bun test --isolate packages` so adapter reconnect timers cannot reach other test files. Run `bun run tsc --noEmit` and `bun run build` separately. Compilation and local ad-hoc signing do not authorize a public release. Never run publishing scripts with credentials during review.
