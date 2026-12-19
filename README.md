# Seoyu

[한국어](README.ko.md)

Seoyu is a collection of self-hosted tools for personal automation. It connects private inboxes, a local knowledge base and publishing workflows without putting your accounts or notes in this repository.

## What you can do

- **Triage messages:** collect Gmail, IMAP and Slack references, route decisions to an owner-only inbox and track delivery receipts.
- **Build a knowledge base:** index approved notes with per-reader access, track research revisions and prepare a static site from selected content.
- **Follow sources:** sync YouTube updates, group related Telegram messages and prepare scheduled digests.
- **Operate personal jobs:** check schedules, preview eligible jobs, track usage and validate restored SQLite databases.
- **Run it day to day:** gajae-way monitor procedures and scripts for an OCI host, a Telegram collector and alert daemon, macOS launch agents and Daily vault skills, deployed with `ops/deploy.sh`.

These are composable tools, not a preconfigured service. Connecting live providers requires your own credentials, grants and scheduling setup. Owner-specific values (chat IDs, hosts, accounts) live in one private settings file described by [config/settings.schema.json](config/settings.schema.json); see [Deployment](docs/system/deployment.md).

## Try it locally

Use Python 3.12+, uv, Node 24 and Bun. Install `age` and `age-keygen` for the encrypted recovery tests. From the repository root:

```sh
ops/test.sh
uv run --frozen python -m workspace.control --help
uv run --frozen python -m workspace.knowledge.capture --help
uv run --frozen python site/gen_home.py --help
```

The tests use synthetic inputs. The control CLI previews jobs only. Keep real profiles, credentials, recovery keys and operational evidence outside the checkout.

[Automation](docs/system/automation.md) · [Deployment](docs/system/deployment.md) · [Runtime boundaries](docs/system/runtime.md) · [Operations](docs/system/operations.md)

## External runtimes

Install [gajae-way](https://github.com/Yeachan-Heo/gajae-way) and [gajae-code](https://github.com/Yeachan-Heo/gajae-code) separately for integrations that need them. Seoyu does not bundle or build either project.

`python3 -m ops.upstreams --latest` compares the [pinned pair](config/upstreams.json) with official release metadata and reports available versions. Update the pins together after checking the gateway’s required engine version. This check does not install software or establish live compatibility.

## License

[AGPL-3.0-only](LICENSE). Seoyu was separated from a modified gajae-way distribution on 2026-12-15. Earlier gateway revisions retain their original notices, including Copyright (C) 2026 Yeachan Heo.
