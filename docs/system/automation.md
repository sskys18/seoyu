# Workspace, Mac, OCI and site automation

## Local workflows

Run these commands from the repository root with `P` pointing to an owner-only directory outside the checkout. Use `umask 077`. Examples use placeholders for account references, never credentials.

```sh
python -m workspace.mail.queue --gmail-db "$P/gmail.sqlite" --triage-db "$P/triage.sqlite" \
  --account-ref "$ACCOUNT_REF" --owner-private-route "$PRIVATE_ROUTE" --limit 100 --offset 0
python -m workspace.knowledge.search --database "$P/index.sqlite" \
  --principal "$PRINCIPAL" --query 'release notes' --limit 5
node oci/tg/feed.mjs "$P/messages.json" "$P/spread.json"
python -m workspace.digest.run_digest "$P/feeds.json" --ledger "$P/digest.sqlite"
```

The mail command accepts one or more existing stores (`--gmail-db`, `--imap-db`, `--slack-db`) for the same account reference. Counts include previously queued references. Advance the offset by the page size for each full page. Search reads an existing index; only a trusted local caller may select a principal. Treat snippets as private.

For the digest, use a JSON array of approved messages with `chatId`, `messageId`, `timestamp` and `text`. Set the feed configuration to `{"feeds":[{"source_id":"telegram","path":"spread.json"}]}`. Export creates a new file without overwriting one; use a fresh filename and matching configuration for later batches. Grouped text may still contain sensitive information. This is a private digest, not a public redaction tool. Preparing the same slot again reuses the ledger entry without sending.

Covers: workspace/**
Covers: mac/**
Covers: oci/**
Covers: site/**

These are opt-in application functions, not automatically running services. Callers provide private state, provider clients and credentials, grants, and any scheduling permissions. Checking out the source does not connect an account or perform a remote write. Keep private storage outside source control; test provider behavior offline with synthetic identities and local fixtures.

- Gmail history handoff starts at the current history ID and stores message references, not message bodies. A stale watermark requires reconciliation instead of replay. Mail triage is a private reference queue; it does not send mail.
- Daily digest preparation reads configured JSON feeds for a Seoul-time slot. Local preparation does not send; delivery requires an explicit provider call. Do not retry an uncertain delivery until its receipt is reconciled.
- YouTube subscription reconciliation records intent before provider writes. Handle quota rejection separately from ambiguous writes, which remain quarantined. A notification signature proves authenticity, not successful subscription mutation.
- Telegram inbox approvals, spread detection, and delivery are separate workflows. Bind an approval to the owner, original message, and exact action. An approval records a decision; it is not evidence that a downstream action occurred. Never send to a shared destination from the private approval handler.
- The knowledge index accepts caller-supplied documents only with explicit principal grants. Publication requires a verified receipt, local ancestry proof, a clean vault, both holds clear, and a content-hash allowlist. Build a new projection, never serve the vault itself; a projection is not proof of deployment.
- Mac CI usage is estimated from observed job intervals. It is not an invoice or proof that a hosted runner will be free. List critical `owner/repository` names in the private usage profile's `required_repositories` array; an omitted required repository fails before totals are computed. Rendered jobs are inert until separately approved and installed.
- Mac wake handling may claim only the current eligible slot. An unresolved delivery is not a failed delivery; reconcile its receipt before retrying. A local tool guard is defense in depth, not a substitute for OS permissions or operator approval.
- The status site accepts aggregate metrics, not raw records. Stage it outside the live document root and review it before publication.
