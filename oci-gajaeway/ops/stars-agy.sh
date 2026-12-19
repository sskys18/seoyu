#!/bin/bash
# Gemini analysis of one starred repo for sources-stars (owner 2026-12-11: agy -p only).
# Usage: bash ops/stars-agy.sh <owner/name>. Prints agy's answer; exits non-zero on agy failure, timeout or empty output.
# agy -p ignores stdin and headless mode denies tool use, so every input goes inside the prompt and agy reads nothing itself.
set -euo pipefail
repo=${1:?usage: stars-agy.sh <owner/name>}
[[ "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || { echo "invalid repo: $repo" >&2; exit 2; }
cd "$(dirname "$0")/.."
readme=$(python3 ops/stars.py readme "$repo" | head -c 12000)
monitors=$(~/gajaeway/bin/gajaeway monitors list --fields name | tr '\n' ' ')
agents=$(head -c 6000 AGENTS.md)
files=$(ls ops x knowledge youtube-sync control | tr '\n' ' ')
ask="아래 자료만 근거로 GitHub 저장소 $repo가 무엇인지 한 줄, 우리 설정의 어디에 어떻게 쓸지(아래 자료에 있는 파일·monitor 이름만), 판정(adopt/try/ref/skip) 하나를 한국어로 답하라. Mac 쪽(gjc 코딩 세션, 볼트, 사이트)과 trading-module도 대상이다. 도구를 쓰지 말고 자료에 없는 것은 추측하지 마라."
prompt=$(printf '%s\n\n[AGENTS.md]\n%s\n\n[monitors]\n%s\n\n[files]\n%s\n\n[README]\n%s\n' "$ask" "$agents" "$monitors" "$files" "$readme")
out=$(timeout 300 ~/.local/agy/antigravity -p "$prompt" --mode plan --model gemini-4-neon-high --print-timeout 280s)
# agy exits 0 even when it produced nothing (e.g. a denied tool); treat that as failure
if [ -z "${out//[[:space:]]/}" ] || [[ "$out" == jetski:* ]]; then echo "agy produced no answer: ${out:0:200}" >&2; exit 1; fi
printf '%s\n' "$out"
