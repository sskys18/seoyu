#!/bin/bash
# Read-only daily check of CVE-2026-98432 (IPv4 TCP ireq_opt UAF) on configured Linux servers.
# Prints a Telegram-ready report; never upgrades or reboots.
# Retire this script and its call in auto_daily.sh once every server runs a fixed kernel
# and the temporary nft mitigation (cve-2026-98432-mitigation.service) has been removed.
set -uo pipefail
CVE=CVE-2026-98432
SSH=(ssh -o ConnectTimeout=15 -o BatchMode=yes -o LogLevel=ERROR)
: "${SEOYU_PROFILE:?SEOYU_PROFILE is required}"
SERVERS=$(/usr/bin/jq -er '.kernel_watch_hosts | if type == "array" then .[] else error("kernel_watch_hosts must be an array") end' "$SEOYU_PROFILE") || {
  echo "[커널] kernel_watch_hosts profile key is required"; exit 1;
}

JSON=$(/usr/bin/curl -fsS -m 30 "https://ubuntu.com/security/cves/$CVE.json") || { echo "[커널] $CVE: Ubuntu CVE API 조회 실패"; exit 1; }
status() {  # status <pkg> <series> -> "<status> <fixed version or ->"; the CVE JSON goes on stdin (too big for argv)
  printf '%s' "$JSON" | python3 -c 'import json,sys
d=json.load(sys.stdin)
for p in d["packages"]:
  if p["name"]==sys.argv[1]:
    for s in p["statuses"]:
      if s["release_codename"]==sys.argv[2]: print(s["status"], s["description"] or "-"); sys.exit()
print("unknown -")' "$1" "$2"
}
ge() {  # ge <running abi e.g. 6.8.0-149> <fixed e.g. 6.8.0-149.149> -> exit 0 if running >= fixed abi
  python3 -c 'import sys
f=lambda v:[int(x) for x in v.replace("-",".").split(".")[:4]]
sys.exit(0 if f(sys.argv[1])>=f(sys.argv[2]) else 1)' "$1" "$2"
}

out="[커널] $CVE 점검"$'\n\n'"서버 상태"; fixed_all=1
while IFS='|' read -r name target pkg series meta; do
  [ -n "$name" ] || continue
  read -r st ver < <(status "$pkg" "$series")
  # shellcheck disable=SC2086
  if ! r=$("${SSH[@]}" $target "uname -r; apt-cache policy $meta | awk '/Candidate:/{print \$2}'; systemctl is-active cve-2026-98432-mitigation" </dev/null 2>&1); then
    out+=$'\n'"  · $name: SSH 실패"; fixed_all=0; continue
  fi
  { read -r running; read -r cand; read -r mit; } <<<"$r"
  line="  · $name: 실행 $running, Ubuntu $st"
  if [ "$st" = released ]; then
    if ge "$(sed -E 's/-[a-z]+$//' <<<"$running")" "$ver"; then
      line+=" $ver, 패치됨 (nft 임시규칙 $mit, 제거 가능)"
    else
      line+=" $ver, 미적용 (후보 $cand) -> apt full-upgrade + 재부팅 필요"; fixed_all=0
    fi
  else
    [ "$ver" != - ] && line+=" ($ver)"
    line+=", 미배포. nft 임시규칙 $mit"; fixed_all=0
  fi
  out+=$'\n'"$line"
done <<<"$SERVERS"
out+=$'\n'"  · grok: 컨테이너 커널(6.12.94+), GCP 이미지 공지로 별도 확인"
[ $fixed_all = 1 ] && out+=$'\n\n'"처리"$'\n'"  · 모든 Ubuntu 서버 패치 완료: kernel_watch 제거 가능"
echo "$out"
