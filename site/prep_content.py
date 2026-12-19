#!/usr/bin/env python3
# Content-copy preprocessing (never touches the vault):
# - title: frontmatter `title`, else the first H1 anywhere (captures put an abstract callout above it), else the
#   file name; the H1 that became the title is removed so it is not shown twice
# - `$` is a ticker/price sign here, not math: single dollars are escaped (`$$ ... $$` blocks stay math)
# - folder `_index.md` -> `index.md` titled after the folder; `YY-MM` folders get an index titled `20YY.MM`
import os, re, sys, json
C = sys.argv[1]
FM = re.compile(r"^---\n(.*?)\n---\n?", re.S)
FENCE = re.compile(r"(^(```|~~~)[^\n]*\n.*?^\2[ \t]*$)", re.S | re.M)
INLINE = re.compile(r"(`+)(?:(?!\1).)+?\1", re.S)
DOLLAR = re.compile(r"(?<!\\)(\$\$.+?\$\$)|(?<!\\)\$", re.S)
H1 = re.compile(r"^# +(.+?)\s*#*[ \t]*$", re.M)

def pretty(name):
    n = re.sub(r"^\d{6}_", "", name)
    n = n.replace("_", " ").strip()
    return n or name

def outside_code(text, fn):
    """Apply fn to the parts of text that are not fenced blocks or inline code."""
    out, pos = [], 0
    for m in FENCE.finditer(text):
        out.append(_inline(text[pos:m.start()], fn)); out.append(m.group(0)); pos = m.end()
    out.append(_inline(text[pos:], fn))
    return "".join(out)

def _inline(text, fn):
    out, pos = [], 0
    for m in INLINE.finditer(text):
        out.append(fn(text[pos:m.start()])); out.append(m.group(0)); pos = m.end()
    out.append(fn(text[pos:]))
    return "".join(out)

def escape_dollars(s):
    return DOLLAR.sub(lambda m: m.group(1) or r"\$", s)

def first_h1(body):
    """(title, body without that line) for the first H1 outside code, or (None, body)."""
    pos = 0
    for m in FENCE.finditer(body):
        h = H1.search(body, pos, m.start())
        if h: return h.group(1).strip(), body[:h.start()] + body[h.end():].lstrip("\n")
        pos = m.end()
    h = H1.search(body, pos)
    if h: return h.group(1).strip(), body[:h.start()] + body[h.end():].lstrip("\n")
    return None, body

for r, ds, fs in os.walk(C):
    if re.fullmatch(r"\d\d-\d\d", os.path.basename(r)) and "index.md" not in fs and "_index.md" not in fs:
        open(os.path.join(r, "index.md"), "w", encoding="utf-8").write(f'---\ntitle: "20{os.path.basename(r).replace("-", ".")}"\n---\n')
    for f in fs:
        if not f.endswith(".md"): continue
        p = os.path.join(r, f); base = f[:-3]
        if base == "_index" and not os.path.exists(os.path.join(r, "index.md")):
            np = os.path.join(r, "index.md"); os.rename(p, np); p = np; base = "index"
        t = open(p, encoding="utf-8").read()
        m = FM.match(t); fm = m.group(1) if m else ""; body = t[m.end():] if m else t
        has_title = re.search(r"^title:\s*\S", fm, re.M)
        h1, rest = first_h1(body)
        title = None
        if has_title:
            ft = re.search(r"^title:\s*(.+)$", fm, re.M).group(1).strip().strip("\"'")
            if h1 and h1.strip() == ft: body = rest
        elif base == "index":
            if os.path.abspath(r) != os.path.abspath(C):
                title = os.path.basename(r)
                if h1: body = rest
        elif h1:
            title, body = h1, rest
        else:
            title = pretty(base)
        if title is not None:
            fm = (fm + "\n" if fm else "") + "title: " + json.dumps(title, ensure_ascii=False)
        body = outside_code(body, escape_dollars)
        new = f"---\n{fm}\n---\n{body}" if fm else body
        if new != t: open(p, "w", encoding="utf-8").write(new)
