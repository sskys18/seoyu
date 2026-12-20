# Deployment and private settings

Covers: oci-gajaeway/**
Covers: vault-scripts/**
Covers: vault-tools/**
Covers: config/settings.schema.json

This layer runs on two hosts beside the external gajae-way gateway (see [runtime](runtime.md)):

- `oci-gajaeway/` is the gateway workspace on the OCI host: monitor procedures and formats (`ops/*.md`), the scripts they call (`ops/*.py`, `ops/*.sh`), the knowledge Core (`knowledge/`), the owner control page (`control/`), Prometheus and Alertmanager rules and user units (`infra/`), and the agent skills (`.gjc/skills/`). The gateway re-reads procedure files at every firing.
- `oci/tg/` is the Telegram collector and alert daemon. `oci/tg/gram` pins its Node dependencies.
- `mac/` holds launchd jobs (`io.seoyu.*.plist`), their launchers (`mac/bin/`) and the Daily and vault-cleanup skills.
- `vault-scripts/` builds Daily inputs and effort dashboards from the vault; `vault-tools/ko_rewrite.py` rewrites vault notes into Korean with a caller-supplied API key.

## Private inputs

Nothing owner-specific is stored in this repository. Every job reads three things the operator provides:

| Variable | Contents |
|---|---|
| `SEOYU_ROOT` | This checkout on the host. |
| `SEOYU_PROFILE` | One JSON file matching `config/settings.schema.json`: chat and bot IDs, hosts, SSH target and key path, login hints, GitHub users, Slack identifiers and private work roots. No secrets; tokens stay in the host keychain or secret store. |
| `SEOYU_PRIVATE` | Owner-only directory with deploy locks (`locks/deployed-*.sha256`, `locks/documented.sha256`), host crontabs (`crontab/<host>`) and the private runbooks the docs gate checks (`docs/system/*.md`). |

A job fails and names the missing key when the profile lacks a value it needs; there are no built-in defaults for private data. Launch agents and units ship as templates. `ops/deploy.sh mac-launchagents` fills `@SEOYU_ROOT@` and `@HOME@`, adds `SEOYU_ROOT`, `SEOYU_PROFILE` and `SEOYU_PRIVATE` to each job's environment, builds `mac/bin/seoyu-daily` from its C source, and stages the plists in `~/Library/LaunchAgents` without loading them. Any other unfilled `@NAME@` token aborts the install.

## Deploying

`ops/deploy.sh <target>` copies a reviewed tree to the host, checks hashes against `SEOYU_PRIVATE/locks`, and refuses drift. It requires all three variables. The OCI knowledge install receives the spread group ID as `--spread-chat` from the Mac profile, so the OCI host needs no profile for that step. Deploying does not upgrade the gateway or its schema.

Company-only jobs (company mail, company research feeds) and X collection are not part of this repository.
