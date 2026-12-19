#!/usr/bin/env python3
"""Rewrite English/mixed vault notes into Korean with K-EXAONE 2.5.

Usage: EXAONE_API_KEY=... ko_rewrite.py <vault-worktree> [--limit N] [--only PATH ...] [--workers N]

Front-matter, fenced code blocks, headings (renderers and [[note#Heading]] links key on them)
and <!-- knowledge:... --> managed regions are never sent. Each prose chunk is rewritten and
accepted only if links, inline code, URLs, tags and the line count of headings/list
markers survive unchanged; otherwise the original chunk is kept and logged.
"""
import argparse, concurrent.futures as cf, json, os, pathlib, re, sys, time, urllib.request

API = "https://api.exaone.ai/v1/chat/completions"
MODEL = "k-exaone_v2.5"
SYSTEM = """너는 마크다운 노트를 한국어로 다시 쓰는 편집자다.
규칙:
- 영어 문장과 설명을 자연스러운 한국어 문장으로 바꾼다. 이미 한국어인 부분은 그대로 둔다.
- 다음은 절대 번역하거나 음역하지 않고 원문 그대로 둔다: 사람·회사·제품·서비스·프로젝트 이름, 코인·토큰 이름과 티커(BTC, Ethereum, USDC 등), 기술·컴퓨터 과학 용어(API, SDK, webhook, cron, commit, branch, deploy, LLM, RAG, smart contract, staking, consensus, latency 등), 약어, 숫자, 날짜, 금액.
- 마크다운 구조를 바꾸지 않는다: 목록 기호, 표 구분선, 줄 수와 줄 순서를 그대로 유지한다.
- [[위키링크]], [텍스트](URL)의 URL, `인라인 코드`, #태그, URL, 파일 경로, 명령어는 한 글자도 바꾸지 않는다. 링크 텍스트도 그대로 둔다.
- `**Action:**`처럼 굵은 글씨로 끝나는 레이블과 `- Next:`는 영어 그대로 둔다 (프로그램이 읽는다).
- 내용을 더하거나 빼거나 요약하지 않는다.
- 결과 마크다운만 출력한다. 설명, 코드 펜스 감싸기 금지."""

import threading
_GATE = threading.Lock()
HANGUL = re.compile(r"[가-힣]")
LATIN = re.compile(r"[A-Za-z]")
FENCE = re.compile(r"^(```|~~~)")
HEADING = re.compile(r"^#{1,6} ")
MANAGED_START = re.compile(r"<!-- *knowledge:[^>]*:start *-->")
MANAGED_END = re.compile(r"<!-- *knowledge:[^>]*:end *-->")
PROTECT = [
    re.compile(r"\[\[[^\]]*\]\]"),
    re.compile(r"\]\([^)]*\)"),
    re.compile(r"`[^`\n]+`"),
    re.compile(r"https?://\S+"),
    re.compile(r"(?<![\w&])#[A-Za-z0-9_/\-가-힣]+"),
    re.compile(r"\*\*[^*\n]+:\*\*"),  # render/parse labels (**Action:**, **Batch totals:**)
    re.compile(r"^- Next:", re.M),
]
STRUCT = re.compile(r"^\s*(#{1,6} |[-*+] |\d+\. |\|)")


def text_ratio(t):
    t = re.sub(r"\A---\n.*?\n---\n", "", t, flags=re.S)
    t = re.sub(r"```.*?```", "", t, flags=re.S)
    t = re.sub(r"<!-- *knowledge:[^>]*:start *-->.*?<!-- *knowledge:[^>]*:end *-->", "", t, flags=re.S)
    for p in PROTECT:
        t = p.sub("", t)
    return len(HANGUL.findall(t)), len(LATIN.findall(t))


def needs(t):
    k, e = text_ratio(t)
    return e >= 40 and k < e * 0.5


def split(text):
    """Yield (kind, chunk) with kind in {keep, prose}."""
    out, lines = [], text.split("\n")
    i = 0
    if lines and lines[0].strip() == "---":
        j = next((n for n in range(1, len(lines)) if lines[n].strip() == "---"), None)
        if j is not None:
            out.append(("keep", "\n".join(lines[: j + 1])))
            i = j + 1
    buf, infence = [], False
    def flush():
        if buf:
            out.append(("prose", "\n".join(buf)))
            buf.clear()
    fence = []
    managed = []
    for line in lines[i:]:
        if managed:
            managed.append(line)
            if MANAGED_END.search(line):
                out.append(("keep", "\n".join(managed))); managed = []
            continue
        if not infence and MANAGED_START.search(line):
            flush(); managed = [line]
            if MANAGED_END.search(line):
                out.append(("keep", line)); managed = []
            continue
        if not infence and HEADING.match(line):
            flush(); out.append(("keep", line)); continue
        if FENCE.match(line.lstrip()):
            if not infence:
                flush(); infence = True; fence = [line]
            else:
                fence.append(line); out.append(("keep", "\n".join(fence))); infence = False; fence = []
            continue
        if infence:
            fence.append(line)
        else:
            buf.append(line)
            if sum(len(x) for x in buf) > 2500 and line.strip() == "":
                flush()
    if infence:
        out.append(("keep", "\n".join(fence)))
    if managed:
        out.append(("keep", "\n".join(managed)))
    flush()
    return out


def sig(t):
    s = [sorted(p.findall(t)) for p in PROTECT]
    s.append([bool(STRUCT.match(l)) for l in t.split("\n")])
    return s


def call(key, chunk):
    body = json.dumps({"model": MODEL, "max_tokens": 32000, "temperature": 0.2,
                       "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": chunk}]}).encode()
    for attempt in range(4):
        with _GATE:  # API limit is 1 request/second and 100/day
            time.sleep(1.1)
        req = urllib.request.Request(API, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        try:
            d = json.load(urllib.request.urlopen(req, timeout=600))
            return d["choices"][0]["message"]["content"] or ""
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 and e.headers.get("x-day-rate-limit-remaining") == "0":
                raise SystemExit("daily quota exhausted")
            time.sleep(10 * (attempt + 1))
        except Exception as e:
            last = e
            time.sleep(10 * (attempt + 1))
    raise last


def rewrite_chunk(key, chunk):
    if not needs(chunk):
        return chunk, "skip"
    out = call(key, chunk).strip("\n")
    out = re.sub(r"^```(?:markdown|md)?\n(.*)\n```$", r"\1", out, flags=re.S)
    lead = chunk[: len(chunk) - len(chunk.lstrip("\n"))]
    trail = chunk[len(chunk.rstrip("\n")):]
    out = lead + out + trail
    if sig(out) != sig(chunk):
        return chunk, "rejected"
    return out, "ok"


def process(key, root, rel, log):
    p = root / rel
    text = p.read_text()
    parts, stats = [], {}
    for kind, chunk in split(text):
        if kind == "keep":
            parts.append(chunk); continue
        new, st = rewrite_chunk(key, chunk)
        stats[st] = stats.get(st, 0) + 1
        parts.append(new)
    new_text = "\n".join(parts)
    if new_text != text:
        p.write_text(new_text)
    log.write(json.dumps({"path": rel, **stats}, ensure_ascii=False) + "\n"); log.flush()
    return rel, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("vault")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--dirs", nargs="*", default=[])
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--log", required=True)
    a = ap.parse_args()
    key = os.environ["EXAONE_API_KEY"]
    root = pathlib.Path(a.vault)
    done = set()
    logp = pathlib.Path(a.log)
    if logp.exists():
        done = {json.loads(l)["path"] for l in logp.read_text().splitlines() if l.strip()}
    if a.only:
        files = a.only
    else:
        import subprocess
        files = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", *(a.dirs or ["."])], capture_output=True, text=True, check=True).stdout.split("\0")
        files = [f for f in files if f.endswith(".md") and not f.startswith(("docs/", "_meta/", ".")) and "/.scripts/" not in f]
    files = [f for f in files if f not in done and needs((root / f).read_text(errors="ignore"))]
    if a.limit:
        files = files[: a.limit]
    print(f"{len(files)} notes to rewrite", flush=True)
    with open(logp, "a") as log, cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(process, key, root, f, log): f for f in files}
        for n, fu in enumerate(cf.as_completed(futs), 1):
            try:
                rel, st = fu.result()
                print(f"[{n}/{len(files)}] {rel} {st}", flush=True)
            except Exception as e:
                print(f"[{n}/{len(files)}] {futs[fu]} ERROR {e}", flush=True)


if __name__ == "__main__":
    main()
