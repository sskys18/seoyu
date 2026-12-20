#!/bin/bash
# Install the SilverBullet blog publisher on the Mac: copy the sender, exporter and its data into a
# checksum-bound directory and render the launchd plist bound to that manifest. Stages only; never
# loads or bootstraps the agent (activation is part of the owner-approved cutover).
#
# usage: ops/sb-install.sh <repo-root> <install-dir> <plist-out>
set -euo pipefail
[ $# -eq 3 ] || { echo "usage: ops/sb-install.sh <repo-root> <install-dir> <plist-out>" >&2; exit 2; }
ROOT=$1; DEST=$2; PLIST=$3
FILES=(
  'mac/ops/sb-send.py:sb-send.py'
  'site/sb_export.py:site/sb_export.py'
  'ops/sb-publish.py:ops/sb-publish.py'
  'site/sb-blog-nginx.conf:site/sb-blog-nginx.conf'
  'site/sb/library-manifest.txt:site/sb/library-manifest.txt'
  'site/brand/favicon.ico:site/brand/favicon.ico'
  'site/brand/icon.png:site/brand/icon.png'
  'site/brand/apple-touch-icon.png:site/brand/apple-touch-icon.png'
  'site/brand/og-image.png:site/brand/og-image.png'
  'mac/ops/io.seoyu.sb-publish.plist:sb-publish.template.plist'
)
[ ! -L "$DEST" ] || { echo "ABORT: unsafe install dir" >&2; exit 2; }
mkdir -p "$DEST"
NAMES=()
for pair in "${FILES[@]}"; do
  src=${pair%%:*}; dst=${pair#*:}
  [ -f "$ROOT/$src" ] && [ ! -L "$ROOT/$src" ] || { echo "ABORT: missing source $src" >&2; exit 2; }
  mkdir -p "$DEST/$(dirname "$dst")"
  [ ! -L "$DEST/$dst" ] || { echo "ABORT: unsafe installed file $dst" >&2; exit 2; }
  install -m 644 "$ROOT/$src" "$DEST/$dst"
  cmp -s "$ROOT/$src" "$DEST/$dst" || { echo "ABORT: readback mismatch $dst" >&2; exit 2; }
  NAMES+=("$dst")
done
# sb-send.py resolves site/ relative to its own parents[2]; the install keeps that layout under DEST/app.
(cd "$DEST" && shasum -a 256 "${NAMES[@]}" > SHA256SUMS.new && mv SHA256SUMS.new SHA256SUMS && shasum -a 256 -c SHA256SUMS >/dev/null)
DIGEST=$(shasum -a 256 "$DEST/SHA256SUMS" | cut -d' ' -f1)
/usr/bin/python3 - "$DEST/sb-publish.template.plist" "$PLIST" "$DIGEST" "$DEST" <<'PY'
import os, plistlib, re, sys
source, destination, digest, dest = sys.argv[1:]
with open(source, 'rb') as stream:
    plist = plistlib.load(stream)
command = plist['ProgramArguments'][2]
for marker in ('@SB_MANIFEST_SHA256@', '@SB_INSTALLED@'):
    if command.count(marker) != 1:
        raise SystemExit(f'invalid plist placeholder {marker}')
plist['ProgramArguments'][2] = command.replace('@SB_MANIFEST_SHA256@', digest).replace('@SB_INSTALLED@', dest)
rendered = plistlib.dumps(plist).replace(b'@SEOYU_ROOT@', os.environ['SEOYU_ROOT'].encode())
if re.search(rb'@[A-Z0-9_]+@', rendered):
    raise SystemExit('unfilled plist placeholder')
plist = plistlib.loads(rendered)
plist.setdefault('EnvironmentVariables', {}).update({name: os.environ[name] for name in ('SEOYU_ROOT', 'SEOYU_PROFILE', 'SEOYU_PRIVATE')})
with open(destination, 'wb') as stream:
    plistlib.dump(plist, stream)
PY
plutil -lint -s "$PLIST"
echo "$DIGEST"
