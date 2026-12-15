#!/usr/bin/env bash
# Local qualification, without hosted credentials or publishing.
# Usage: TMPDIR=/absolute/isolated/test-root scripts/ci-local.sh
# Exit code is non-zero if any gate fails.

set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
scratch="$(cd "${TMPDIR:?provide a private test directory outside this checkout}" && pwd -P)"
case "$scratch/" in
	"$PWD/"*) printf 'Test workspaces must be outside the service checkout.\n' >&2; exit 2 ;;
esac
export TMPDIR="$scratch" GIT_CEILING_DIRECTORIES="${scratch%/*}"
if git -C "$scratch" rev-parse --is-inside-work-tree; then
	printf 'Test root must not resolve to a worktree.\n' >&2
	exit 2
fi

fail=0
run() {
	local label="$1"
	shift
	printf '\n=== %s ===\n' "$label"
	if "$@"; then
		printf '[PASS] %s\n' "$label"
	else
		printf '[FAIL] %s (rc=%d)\n' "$label" "$?"
		fail=1
	fi
}

expected_bun="$(bun -e 'console.log(require("./package.json").packageManager.split("@")[1])')"
actual_bun="$(bun --version)"
printf 'bun: workflow pins %s, local has %s\n' "${expected_bun:-unknown}" "$actual_bun"
if [ -z "$expected_bun" ] || [ "$expected_bun" != "$actual_bun" ]; then
	printf 'Bun version mismatch.\n' >&2
	exit 2
fi

bun install --frozen-lockfile --ignore-scripts
run "biome ci packages/" bunx --no-install biome ci packages/
run "tsc --noEmit" bun run typecheck
run "bun test packages/" env -i HOME="$HOME" PATH="$PATH" LANG="$LANG" USER="$USER" SHELL="$SHELL" TMPDIR="$scratch" GIT_CEILING_DIRECTORIES="$GIT_CEILING_DIRECTORIES" bun test --isolate packages/
run "integration tests" ops/test.sh
if [ "${SEOYU_E2E_GJC:-}" = "1" ]; then
	run "persistent-session real GJC E2E" env SEOYU_E2E_GJC=1 bun test packages/gateway/test/persistent-session.e2e.test.ts
else
	printf '\n=== persistent-session real GJC E2E ===\n'
	printf '[SKIP] set SEOYU_E2E_GJC=1 with inherited provider credentials to run the scratch broker check\n'
fi
run "bench gate" env SEOYU_BENCH=1 bun test packages/gateway/bench

printf '\n=== summary ===\n'
if [ "$fail" -eq 0 ]; then
	printf 'all gates passed (commit %s)\n' "$(git rev-parse --short HEAD)"
else
	printf 'at least one gate FAILED (commit %s)\n' "$(git rev-parse --short HEAD)"
fi
exit "$fail"
