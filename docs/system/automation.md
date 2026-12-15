# Private automation boundaries

Covers: workspace/**
Covers: mac/**
Covers: oci/**
Covers: site/**

These integrations are opt-in. No scheduler, provider or user account is activated by installing the source tree. Private storage must be outside source control. Run provider tests offline with synthetic identities.

- Mail starts at the current history ID. A stale watermark requires reconciliation, not replay. The local inbox contains message references, not mail bodies.
- Digest preparation uses configured JSON feeds and a Seoul-time slot. Never retry an uncertain delivery until a provider receipt establishes the result. Do not enable social collectors.
- Subscription reconciliation records intent before provider writes. Inspect quota failures separately from ambiguous writes. A notification signature proves authenticity, not successful subscription mutation.
- Telegram clustering, delivery and approvals are separate state machines. Bind approvals to the owner, original message and exact action. Approval does not submit an application. Never send to a shared destination from the private approval handler.
- The knowledge index requires explicit principal grants. Publication requires an applied receipt, local ancestry proof, a clean vault, both holds clear, and a content-hash allowlist. Build a new projection, never serve the vault itself. A projection is not proof of deployment.
- Mac CI usage is calculated from observed job intervals. It is not an invoice or proof that a hosted runner will be free. Rendered jobs are inert until separately approved and installed.
- List critical `owner/repository` names in the private usage profile's `required_repositories` array. A successful API response that omits a required repository, including one hidden by visibility filters, fails before any job totals are computed. Never infer a zero bill from an incomplete listing.
- Mac wake handling must only claim the current eligible slot. An unresolved delivery is not a failed delivery. Reconcile its receipt before retrying. A local tool guard is defense in depth, not a substitute for OS permissions or operator approval.
- The status site accepts aggregates, not raw records. Stage it outside the live document root and review the result before any publication.
