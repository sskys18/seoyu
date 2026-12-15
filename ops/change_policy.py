"""Inspect untrusted Git objects without checking out or executing them."""

import re
import subprocess
import sys
from pathlib import PurePosixPath

OID = re.compile(r"[0-9a-f]{40}")
PRIVATE = {".git", ".gjc", ".seoyu", "evidence", "private", "backups", "node_modules"}
DENIED = (".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".age", ".bundle")
MAX_BLOB = 2 * 1024 * 1024


def git(*args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], stderr=subprocess.DEVNULL
    )


def check_path(raw):
    path = raw.decode("utf-8")
    parts = PurePosixPath(path.casefold()).parts
    if (
        not parts
        or not path.isprintable()
        or "\\" in path
        or any(p in PRIVATE or p.startswith(".env") or p in ("..", "/") for p in parts)
        or parts[-1].endswith(DENIED)
    ):
        raise ValueError("restricted path")


def inspect_range(base, head):
    if not OID.fullmatch(base) or not OID.fullmatch(head):
        raise ValueError("invalid object id")
    if git("rev-parse", "HEAD").strip().decode() != base:
        raise ValueError("base mismatch")
    git("merge-base", base, head)
    revisions = (
        git("rev-list", "--max-count=257", f"{base}..{head}").decode().splitlines()
    )
    if not 1 <= len(revisions) <= 256:
        raise ValueError("invalid revision count")
    seen = set()
    total = 0
    for revision in revisions:
        raw = git(
            "diff-tree",
            "--no-commit-id",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--root",
            "-m",
            "-r",
            "-z",
            "--raw",
            "--no-abbrev",
            revision,
        )
        fields = raw.split(b"\0")
        if fields.pop() != b"" or len(fields) % 2:
            raise ValueError("invalid tree diff")
        for meta, path in zip(fields[::2], fields[1::2], strict=True):
            _, mode, _, blob, status = meta.decode("ascii").split()
            if status == "D":
                continue
            if mode not in ("100644", "100755") or not OID.fullmatch(blob):
                raise ValueError("unexpected object mode")
            # Only the reviewed, empty Compose template is permitted.
            if (path, blob) != (
                b".env.example",
                "fc6c17e530e1c7024cb2ac1637146cb7247e31c1",
            ):
                check_path(path)
            if blob in seen:
                continue
            size = int(git("cat-file", "-s", blob))
            total += size
            if size > MAX_BLOB or total > 32 * 1024 * 1024 or len(seen) >= 4096:
                raise ValueError("manual size review required")
            data = git("cat-file", "blob", blob)
            if b"\x00" in data or re.search(
                rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", data
            ):
                raise ValueError("manual content review required")
            data.decode("utf-8")
            seen.add(blob)
    return len(revisions), len(seen)


if __name__ == "__main__":
    try:
        commits, blobs = inspect_range(sys.argv[1], sys.argv[2])
    except (IndexError, ValueError, OSError, subprocess.CalledProcessError):
        sys.exit(
            "Change policy rejected this range. Review locally without executing proposed code."
        )
    print(f"Inspected {commits} commits and {blobs} distinct blobs.")
