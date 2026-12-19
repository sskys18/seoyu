# State inspection

Prefer supported runtime surfaces first:

```sh
seoyu status
seoyu sessions list --json
seoyu sessions inspect <origin-key-or-index>
seoyu ops cycle --json
seoyu memory audit
```

Use supported read-only projections: `seoyu ops cycle|deliveries|integrity` while the gateway is online, and `seoyu-gateway census` while it is stopped. Do not inspect the database file directly.

`seoyu ops cycle --json` includes up to five recent monitor failures in `monitorFailures`, with bounded, sanitized cause details. Use those codes and details to diagnose dispatch failures; never query `monitor_failures` directly.

Do not edit ledger, session, or migration rows by hand to make an incident look resolved. Preserve the evidence and repair through the owning runtime operation.
