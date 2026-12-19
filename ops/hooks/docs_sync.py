"""Local docs policy. Compare HEAD with the index, or selected working files for GJC."""
import os
import re
import subprocess
import sys
from pathlib import Path


def git(*args):
    return subprocess.check_output(['git', '--literal-pathspecs', *args], text=True)


def pages(ref):
    if ref == ':':
        names = git('ls-files', '-z', 'docs/system').split('\0')
    elif ref == 'HEAD:':
        names = git('ls-tree', '-rz', '--name-only', 'HEAD', '--', 'docs/system').split('\0')
    else:
        names = [str(p) for p in Path('docs/system').glob('*.md')]
    result = {}
    for name in names:
        if re.fullmatch(r'docs/system/[^/]+\.md', name):
            result[name] = git('show', ref + name) if ref else Path(name).read_text()
    return result


def coverage(docs):
    mapping = {}
    for page, text in docs.items():
        for line in text.splitlines():
            if line.startswith(('Covers:', 'Local-Covers:')):
                for pattern in line.split()[1:]:
                    mapping.setdefault(pattern, set()).add(page)
    return mapping


def body(text):
    # Ignore headings, mapping metadata, wrapping and standalone update dates.
    text = re.sub(r'<!--.*?-->', '', text, flags=re.S)
    return ' '.join(word for line in text.splitlines() if not re.match(
        r'^\s*(?:#|Covers:|Local-Covers:|(?:last\s+)?updated\s*:?\s*\d{4}-\d\d-\d\d|\d{4}-\d\d-\d\d\s*$)', line, re.I)
        for word in line.split())


def check(paths=None):
    staged = paths is None
    base = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', 'HEAD'], stdout=subprocess.DEVNULL).returncode == 0
    old = pages('HEAD:') if base else {}
    new = pages(':' if staged else '')
    mapping = coverage(new)
    for pattern, owners in coverage(old).items():
        mapping.setdefault(pattern, owners)
    roots = {p.split('/', 1)[0] for p in mapping if '/' in p}
    if staged:
        # Ignore trailing whitespace and blank lines, not meaningful indentation.
        paths = git('diff', '--cached', '--no-renames', '--name-only', '-z').split('\0')
    errors = []
    for path in sorted(set(paths)):
        if not path or re.search(r'(^|/)(tests?/|test_[^/]+\.py$)|\.(test|spec)\.[cm]?[jt]sx?$', path):
            continue
        if re.fullmatch(r'ops/(?:documented|deployed-[^/]+)\.sha256', path):
            continue
        matches = [p for p in mapping if path == p or (p.endswith('/') and path.startswith(p))]
        if not matches:
            if path.partition('/')[0] in roots:
                errors.append(f'{path}: missing docs/system coverage')
            continue
        owners = mapping[max(matches, key=len)]
        if len(owners) != 1:
            errors.append(f'{path}: ambiguous documentation coverage')
            continue
        page = next(iter(owners))
        if page in new and body(new[page]) and body(new[page]) != body(old.get(page, '')):
            continue
        if base and (staged or git('ls-files', '--', path)):
            args = ['--cached'] if staged else []
            diff = git('diff', *args, '--no-ext-diff', '--no-textconv', '--ignore-space-at-eol', '--ignore-blank-lines', 'HEAD', '--', path)
            if not diff:
                continue
        errors.append(f'{path}: update {page}' + (' and stage it' if staged else ''))
    return errors


if __name__ == '__main__':
    os.chdir(git('rev-parse', '--show-toplevel').strip())
    problems = check(sys.argv[2:] if sys.argv[1:2] == ['--working'] else None)
    for problem in problems:
        print(problem)
    sys.exit(bool(problems))
