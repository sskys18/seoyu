#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export UV_PROJECT_ENVIRONMENT="$PWD/evidence/runtime/pyenv"
export TMPDIR="$PWD/evidence/runtime"
mkdir -p "$TMPDIR"
uv sync --frozen --no-build --no-install-project
python="$UV_PROJECT_ENVIRONMENT/bin/python"
"$python" -m pytest -q tests site/tests workspace/digest mac/ci-usage mac/skills
node --test oci/tg/*.test.mjs workspace/youtube-sync/*.test.mjs
bun test --isolate ./mac/gjc-extensions/policy-guard
"$python" -m ops.system_catalog --source-root packages --source-root scripts \
  --source-root ops --source-root config --source-root workspace --source-root tests \
  --source-root mac --source-root oci --source-root site
