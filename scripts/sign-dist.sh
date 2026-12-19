#!/bin/sh
# Re-sign the compiled dist/ binaries with one stable local code-signing identity.
#
# `bun build --compile` emits ad-hoc signatures (identifier "a.out"). macOS privacy
# grants (TCC: Documents, Desktop, Downloads, Full Disk Access) for an ad-hoc binary
# are pinned to that build's exact hash, so every rebuild re-prompts, and a gateway
# child reading ~/Documents blocks in the kernel until someone clicks Allow
# (2026-09-29: one prompt stayed unanswered for 7h37m and wedged every reply).
# A certificate signature with a fixed identifier yields a designated requirement
# that survives rebuilds, so a grant is given once.
#
# The identity comes from SEOYU_CODESIGN_IDENTITY or ~/.seoyu/codesign-identity
# (first line: SHA-1 or common name from `security find-identity -v -p codesigning`).
# Without either, refresh the local ad-hoc signatures after compilation.
set -eu

[ "$(uname -s)" = "Darwin" ] || exit 0

identity="${SEOYU_CODESIGN_IDENTITY:-}"
identity_file="${HOME}/.seoyu/codesign-identity"
if [ -z "$identity" ] && [ -r "$identity_file" ]; then
	identity="$(head -n 1 "$identity_file")"
fi
if [ -z "$identity" ]; then
	identity="-"
fi

cd "$(dirname "$0")/../dist"
for pair in seoyu:cli seoyu-gateway:gateway seoyu-slack:slack seoyu-discord:discord \
	seoyu-telegram:telegram seoyu-admin:admin; do
	file="${pair%%:*}"
	codesign --force --sign "$identity" --identifier "dev.seoyu.${pair##*:}" "$file"
	codesign --verify --strict "$file"
done
