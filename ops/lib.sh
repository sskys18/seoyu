# Shared helpers for ops scripts. Source it: . "$(dirname "$0")/lib.sh"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
: "${SEOYU_PROFILE:?SEOYU_PROFILE is required}"
: "${SEOYU_PRIVATE:?SEOYU_PRIVATE is required}"
OCI_TARGET=$(jq -er '.oci_ssh_target // error("missing profile key: oci_ssh_target")' "$SEOYU_PROFILE")
OCI_KEY=$(jq -er '.oci_ssh_key // error("missing profile key: oci_ssh_key")' "$SEOYU_PROFILE")
CHAT=$(jq -er '.owner_chat_id // error("missing profile key: owner_chat_id")' "$SEOYU_PROFILE")
STATE="$ROOT/evidence/ops"; mkdir -p "$STATE"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin"

# ox <command>: SSH to the OCI host.
ox() { ssh -i "$OCI_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=15 -o BatchMode=yes \
  -o ServerAliveInterval=10 -o ServerAliveCountMax=3 "$OCI_TARGET" "$@"; }

# tg <text>: send a plain-text owner notification using the token in the Mac keychain.
tg() {
  local token; token=$(security find-generic-password -s seoyu-ops-bot -w 2>/dev/null) || { echo "no bot token in keychain" >&2; return 1; }
  curl -sS -m 20 -o /dev/null -w '%{http_code}' "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=$1" --data-urlencode "disable_web_page_preview=true"
}

log() { echo "$(date '+%F %T') $*" >> "$STATE/$(basename "$0" .sh).log"; }
