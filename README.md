> Seoyu is a modified distribution of [gajae-way](https://github.com/Yeachan-Heo/gajae-way), based on upstream `01b20710`. Modified 2026-12-14. Local development build only.

# seoyu

**Put your GJC coding agent in Discord/Slack/Telegram: it answers, remembers, and runs real coding work from chat.**

<p align="center">
  <img src="assets/logo-horizontal.png" alt="seoyu" width="640">
</p>

<p align="center"><sub>Mascot artwork is a derivative of <a href="https://github.com/Yeachan-Heo/gajae-code">gajae-code</a>'s branding - see <a href="assets/NOTICE.md">assets/NOTICE.md</a> for attribution.</sub></p>

<p align="center">
  <a href="https://github.com/sskys18/seoyu/actions/workflows/build.yml"><img alt="Build" src="https://github.com/sskys18/seoyu/actions/workflows/build.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg"></a>
  <img alt="Bun" src="https://img.shields.io/badge/bun-%3E%3D1.4.0-000000?logo=bun&logoColor=white">
  <img alt="Runtime" src="https://img.shields.io/badge/runtime-TypeScript-3178C6?logo=typescript&logoColor=white">
</p>

<p align="center"><strong>Your AI shouldn't live in a browser tab. It should live in your DMs.</strong></p>

seoyu is a runtime that turns an AI coding agent into a *resident persona* - one that sits in your Discord, Telegram, and Slack, remembers you in plain Markdown, wakes itself up on a schedule, and keeps every conversation in its own private head. No new place to check for ordinary conversation - you just talk to it where you already talk. An optional local `seoyu-admin` console exists for the operator, not for everyday chat.

```text
Discord / Telegram / Slack ──> seoyu gateway ──> your persona (gjc)
                              │
                    Markdown memory + scheduled/event monitors
```

Chat frontends are easy. What is hard is everything that happens when a real bot has to stay up for months: crashes mid-reply, two messages racing the same conversation, an agent that forgets who you are, an agent that confuses one room for another, an agent that answers a message you never sent. seoyu is the boring, durable layer that handles those - so the persona on top can be interesting.

## Why this exists

- **One presence, many rooms - never one blur.** Every conversation is a validated origin (`platform/kind/conversationId`) with its own session and epoch. Your DM is not your team channel. `/new` rebinds *that* conversation and leaves the others untouched. This separates conversation context, not tenants: the persona shares its workspace, memory, and host permissions across rooms.
- **Memory you can read with `cat`.** Turns and monitor output land in `$SEOYU_HOME/memory` as Markdown across a small set of canonical axes. It is your filesystem, your git history, your grep - not a vector blob you have to trust.
- **It acts without being asked.** Cron and event monitors give the persona its own turns, so it can canonicalize memory on a schedule or audit itself each morning while you sleep.
- **Delivery is ledgered, not hoped for.** Replies get a durable record before they go out. After a crash, a send whose outcome was uncertain is reissued and *visibly labeled a duplicate* instead of quietly pretending nothing happened.
- **It knows when to shut up.** A `dmPolicy`-accepted DM engages without needing a mention. Group traffic is mention-gated unless you explicitly open a channel - and an opened channel still lets the persona choose silence over noise.
- **Safety floors gjc always sees.** Every persona turn carries non-configurable ActionGuard system guidance forbidding unrecoverable commands (recursive removal of `/`, filesystem formatting, raw device writes, fork bombs) and recursive deletion of `$HOME` itself or absolute paths outside `$HOME` and `$SEOYU_HOME`; the gateway does not execute or intercept persona commands itself. A configured monitor script is separately checked against the same floors before it runs.
- **Standalone binaries, not a stack.** `bun run build` emits compiled executables. Production hosts run those under launchd/systemd; the source checkout stays on your laptop.

## What it feels like

- Send a DM that your `dmPolicy` accepts (`owner-only`, `allowlist`, or `open`) and talk normally. Your bot responds in that conversation's own ongoing context.
- In a group, it normally waits for a mention or a native reply to the bot. You can explicitly open a configured channel for normal conversation; author and audience policies still apply.
- Send `/new` when you want a fresh start in that conversation. It confirms that a fresh session has started.
- Discord shows reaction-gradient presence for gateway-engaged turns, including unmentioned turns in open channels, plus the platform's native typing indicator. Discord's `statusReactions` can select `static` or `off`. Slack shows reaction-gradient presence for accepted DMs and addressed group turns (including messages in an adapter-configured `open` channel), plus a native assistant status line (`<app> <status>`, via `assistant.threads.setStatus`) anchored to the reply thread root, or to the triggering message in a DM. The gradient uses phase markers, an advancing clock, and an effort digit (tool calls, falling back to output tokens) reacted directly onto the message it is answering - never a posted or edited status message. Presence stays up through mid-work messages while the turn keeps working, with stale-presence cleanup if progress stops.
- Replies are protected by a durable delivery record. After a crash, a send whose outcome was uncertain may be reissued; when it was, it is visibly labeled as a duplicate rather than silently pretending it was not.
- Discord replies can attach local files when the response contains a standalone `MEDIA:/absolute/path/to/file` line outside a code fence. Uploads are disabled unless `mediaDirectories` is configured in `$SEOYU_HOME/adapter-discord.json`; files must resolve inside those directories. The adapter removes the directive from the visible text and sends the file natively with its caption; uploads are limited to 10 files and 25 MiB total per message.
- Slack and Telegram replies upload files through the gateway: each standalone `MEDIA:/absolute/path` line naming a file inside the persona workspace (or a configured `outboundFileRoots` directory) becomes its own durable delivery in the same thread or forum topic as the reply, at most 5 files of 50 MiB each per reply. Telegram sends JPEG/PNG/WebP images up to 10 MB as photos and everything else (including GIFs and photos Telegram refuses) as documents.
- Conversations and useful monitor output are captured under your own `$SEOYU_HOME/memory` directory as readable Markdown, not hidden in a proprietary store.

Discord, Slack, and Telegram forward static PNG/JPEG attachments as native model image inputs. Images are resized and JPEG-compressed; fine text and other detail may be lost. Each message supports up to four images, with a 20 MiB source limit per image, a 16-megapixel limit, and a 96 KiB combined prepared-image budget. Other formats such as GIF and WebP remain attachment descriptions rather than native images, with captions and sibling files preserved. Unsafe downloads are rejected. A supported PNG/JPEG preparation failure never becomes a successful text-only turn: it is recorded in sanitized adapter diagnostics without posting into a conversation whose authorization is unknown. An already-admitted prompt that exceeds the SDK frame limit receives a visible failure notice. Prepared images and platform-neutral metadata are stored with their inbound message; historical markers contain no source URL, and native image data is included only for that message's current turn. Image understanding still requires a vision-capable model. Adapters require the gateway's `chat.images` capability; an older gateway rejects new adapters, including for text traffic, so upgrade the gateway first and verify this capability before updating adapters.

## Packages

The Bun workspace under `packages/` is divided by responsibility:

| Package | Responsibility |
|---|---|
| [`@gajae-gateway/protocol`](packages/protocol) | Versioned NDJSON frames, negotiation, verb/event catalogues, and canonical origins. |
| [`@gajae-gateway/sdk`](packages/sdk) | Client for the gateway's Unix-domain socket or stdio transport. |
| [`@gajae-gateway/cli`](packages/cli) | Owner commands over the gateway socket. |
| `@gajae-gateway/gateway` | Daemon: configuration, SQLite state, sessions, delivery, memory, monitors, and the `gjc` boundary. |
| `@gajae-gateway/adapter-discord` | Discord ingress and outbound delivery, including typing hints and the reaction-gradient presence. |
| `@gajae-gateway/adapter-telegram` | Telegram ingress and outbound delivery (Markdown sent as Telegram HTML, renderer adapted from GJC with local fixes). |
| `@gajae-gateway/adapter-slack` | Slack ingress over Socket Mode, mrkdwn and file delivery, reactions, reaction-gradient working presence, opt-in live replies, and missed-message recovery. |
| `@gajae-gateway/admin` | Local operator web console. |
| `@gajae-gateway/home` | Shared home layout and process ownership leases. |
| [`@gajae-gateway/images`](packages/images) | Bounded image downloads, validation, and portable PNG/JPEG preparation. |
| `@gajae-gateway/log` | Shared structured logging. |
| `@gajae-gateway/subsession` | GJC session boundary. |
| `@gajae-gateway/conformance` | Protocol conformance checks for CI/tests. |

This Bun workspace is built locally from source. Its packages are organized by responsibility, and the runtime is compiled into standalone binaries.

For how memory, monitors, and the gateway work end to end, see [the documentation](docs/).

## Quick Start

**Build and run from source**

Requirements: Bun ≥1.4.0 and an authenticated GJC source profile at `~/.gjc/agent` (credentials and model configuration). The runtime uses the exact GJC version pinned in [`packages/gateway/package.json`](packages/gateway/package.json), currently 0.22.0, installed privately under `$SEOYU_HOME/gjc`; a `gjc` on your PATH is not sufficient.

```sh
# Clone and enter the repository
git clone https://github.com/sskys18/seoyu.git
cd seoyu

# Build the binaries
bun install --frozen-lockfile
bun run build

export SEOYU_HOME="$HOME/.seoyu"

# Bootstrap the private, pinned GJC using the source checkout's installer
bun -e 'import { installPinnedGjc } from "./packages/cli/src/gjc-install.ts"; const { gjc } = await Bun.file("packages/gateway/package.json").json(); await installPinnedGjc({ home: process.env.SEOYU_HOME!, version: gjc.version });'

# Validate platform credentials and write configuration (does not start services)
./dist/seoyu setup

# Snapshot the authenticated source profile into the private broker agent directory
# Run this before starting the broker; --from DIR selects a different source profile
./dist/seoyu setup --broker-agent

# Validate configuration before starting processes
./dist/seoyu-gateway config check
```

Setup asks which adapters to configure and for your platform user ID(s). The default `dmPolicy` is `allowlist`: without any owner/allowlist IDs, all DMs are declined. Discord setup can infer the application owner - for a user-owned app it allows DMs from that owner; for a Team-owned app the members are authorized at runtime by the adapter instead, refreshed every 10 minutes so removing someone from the Team revokes their access without a restart (issue #862); Slack and Telegram users should supply their own IDs. Complete each platform's app installation and permissions before chatting.

Start the broker, gateway, and each configured adapter in separate terminals, in that order. Set the same `SEOYU_HOME` in every terminal and run from the checkout:

```sh
# Terminal 1: keep the broker running
export SEOYU_HOME="$HOME/.seoyu"
./dist/seoyu-gateway broker

# Terminal 2: keep the gateway running
export SEOYU_HOME="$HOME/.seoyu"
./dist/seoyu-gateway daemon

# Terminal 3: choose the adapter you configured (or use another terminal for each)
export SEOYU_HOME="$HOME/.seoyu"
./dist/seoyu-discord    # alternatives: ./dist/seoyu-slack or ./dist/seoyu-telegram

# Another terminal: inspect readiness, then test a DM from an allowed user
export SEOYU_HOME="$HOME/.seoyu"
./dist/seoyu status
./dist/seoyu ops cycle --json
```

There is no dispatchable `seoyu up` command. For persistent deployment, `seoyu services install --bin-dir DIR` writes launchd/systemd definitions; installation does not load or start them. `DIR` is the absolute directory containing the binaries and the adjacent `package.json` used by `update`. Follow the service-manager instructions in the [Deployment Guide](docs/deployment.md).

**Docker Compose: setup helper, not a complete runtime stack**

The checked-in Compose file can build the image and run platform credential setup:

```sh
docker compose build setup
docker compose run --rm -it setup seoyu setup
docker compose run --rm --no-deps -T setup seoyu setup --status
```

It is not a ready-to-chat deployment: it has no broker service, private pinned-GJC installation, or broker-agent provisioning step. The image's `/usr/local/bin/gjc` does not replace the private executable required by the runtime. Model credentials must also be provisioned. Adapter services are profile-gated (`discord`, `slack`, `telegram`); setup writes their configuration but does not activate Compose profiles, so plain `docker compose up` starts no adapters. Use the local procedure above unless you supply the missing container orchestration.

## Getting a Discord Bot Token

When you run `seoyu setup` and select Discord, you'll see step-by-step guidance for getting your bot token:

1. Go to [Discord Developer Portal](https://discord.com/developers/applications)
2. Click **New Application**, name it (e.g., "My seoyu agent")
3. Go to **Bot** → **Add Bot**
4. Under **TOKEN**, click **Reset Token** → **Yes, do it!**
5. Click **Copy** to copy your bot token
6. **Important**: Scroll down to **GATEWAY INTENTS** and enable **MESSAGE CONTENT INTENT** (lets the bot read messages, not just user names)
7. Click **Save Changes**
8. Paste the token when prompted

After validation, you'll receive a ready-to-click **invite link** that you can share with others or click yourself to add the bot to your Discord server. The link includes the required permissions automatically.

## Make it yours

Put `SOUL.md`, `AGENTS.md`, and `USER.md` in `$SEOYU_HOME/workspace`. `SOUL.md` and `USER.md` are read for each turn. gjc discovers `AGENTS.md` when a session starts; a later edit or deletion supersedes that project-context copy on the next turn. The workspace is also your persona's working directory. Keep the home directory private: it contains configuration, the gateway database, your workspace, and memory.

- [Deployment guide](docs/deployment.md) - configuration, credentials, and service-manager setup
- [Memory guide](docs/memory.md) - readable memory and search
- [Monitor guide](docs/monitors.md) - scheduled and event-driven work
- [Architecture](docs/architecture.md) - protocol and reliability details
- [Operator runbook](docs/runbooks/seoyu-v1.md) - recovery and troubleshooting

## Development

This repository is a Bun/TypeScript workspace. Local source builds require Bun ≥1.4.0. Running the built service also requires an authenticated GJC source profile at `~/.gjc/agent` and platform credentials under `$SEOYU_HOME`.

```sh
bun install --frozen-lockfile
bun run build
bun run test
```

`bun run test` runs package tests in isolated Bun workers. `bun run build` compiles the gateway, adapters, admin, and CLI into standalone binaries under `dist/`.

### CI

[`build.yml`](.github/workflows/build.yml) runs on every push and pull request: Biome, `tsc --noEmit`, isolated package tests, and the frozen-corpus benchmark gate, each across macOS arm64, Linux x64, and Linux arm64. A separate Linux x64 job validates Compose, builds its setup image, and exercises `setup --status`; it does not test a live broker-backed chat deployment.

## License

Copyright (C) 2026 Yeachan Heo. Licensed under the [GNU Affero General Public License v3.0](LICENSE).
