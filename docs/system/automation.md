# Workspace, Mac, OCI and site automation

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
