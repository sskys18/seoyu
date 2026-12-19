#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export UV_PROJECT_ENVIRONMENT="$PWD/evidence/runtime/pyenv"
export TMPDIR="$PWD/evidence/runtime"
mkdir -p "$TMPDIR"
uv sync --frozen --no-build --no-install-project
python="$UV_PROJECT_ENVIRONMENT/bin/python"
# Imported OCI tests drive real better-sqlite3 from the Telegram collector's locked dependencies.
(cd oci/tg/gram && npm ci --no-audit --no-fund --silent)
"$python" -m pytest -q tests site/tests workspace/digest mac/ci-usage mac/skills vault-scripts
# Node helpers shell out to python3 for YAML parsing; use the locked environment.
PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH" node --require ./tests/fake-profile.cjs --test \
  oci/tg/*.test.mjs tests/*.test.js oci-gajaeway/control/lib.test.mjs workspace/youtube-sync/*.test.mjs
bun test --isolate ./mac/gjc-extensions/policy-guard
"$python" -m ops.system_catalog \
  --source-root ops --source-root config --source-root workspace --source-root tests \
  --source-root mac --source-root oci --source-root oci-gajaeway --source-root site --source-root vault-scripts --source-root vault-tools
