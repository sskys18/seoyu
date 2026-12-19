#!/usr/bin/env python3
"""collect.py: print this Mac's software inventory as one JSON object (for push.sh).

Only names and versions leave the Mac: macOS version, every .app in /Applications and ~/Applications with its
bundle version and, for apps embedding Chromium (Electron or a Chromium-based browser framework), the Chromium
version found in the framework binary, Homebrew formula and cask versions, and Aside extension names and versions
(wallet extensions for crypto incident checks). gajae-way compares this with
security research items (oci-gajaeway/ops/research.md).
"""
import json
import os
import platform
import plistlib
import re
import subprocess
import time
from pathlib import Path

CHROME = re.compile(rb"Chrome/(\d{2,3}\.0\.\d{3,5}\.\d{1,4})")


def bundle_version(app: Path) -> dict:
    with open(app / "Contents" / "Info.plist", "rb") as f:
        p = plistlib.load(f)
    return {"id": p.get("CFBundleIdentifier", ""), "version": str(p.get("CFBundleShortVersionString", ""))}


def chromium_version(app: Path) -> str | None:
    fw = app / "Contents" / "Frameworks"
    if not fw.is_dir():
        return None
    names = {"Electron Framework", "Chromium Embedded Framework", f"{app.stem} Framework"}
    for d in fw.glob("*.framework"):
        if d.stem not in names:
            continue
        binary = d / d.stem
        if not binary.exists():
            continue
        with open(binary, "rb") as f:
            m = CHROME.search(f.read())
        if m:
            return m.group(1).decode()
    return None


def apps() -> list:
    out = []
    for root in (Path("/Applications"), Path.home() / "Applications"):
        for app in sorted(root.glob("*.app")) + sorted(root.glob("*/*.app")):
            try:
                rec = {"name": app.stem, "path": str(app).replace(str(Path.home()), "~"), **bundle_version(app)}
            except (OSError, plistlib.InvalidFileException):
                continue
            chromium = chromium_version(app)
            if chromium:
                rec["chromium"] = chromium
            out.append(rec)
    return out


def brew_formulae() -> dict:
    r = subprocess.run(["/opt/homebrew/bin/brew", "list", "--versions", "--formula"], capture_output=True, text=True,
                       check=True, env={**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"})
    return {name: vers for name, *vers in (line.split() for line in r.stdout.splitlines() if line.strip())}


def brew_casks() -> dict:
    # read the Caskroom directly: `brew list --cask --versions` refuses to load casks from untrusted taps
    room = Path("/opt/homebrew/Caskroom")
    return {c.name: sorted(v.name for v in c.iterdir() if v.is_dir() and not v.name.startswith("."))
            for c in sorted(room.iterdir()) if c.is_dir()}


def browser_extensions() -> list | None:
    """Wallet extensions (MetaMask, Rabby, ...) for crypto incident checks (owner 2026-11-09); names and versions only.

    Returns None when Aside's folder cannot be read. macOS blocks the launchd job from it (Operation not permitted,
    seen 2026-11-11), and an empty list there would read as "no wallet extensions installed"."""
    base = Path.home() / "Library/Application Support/Aside"
    try:
        os.listdir(base)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    out = []
    for manifest in sorted(base.glob("*/Extensions/*/*/manifest.json")):
        ext = manifest.parent.parent
        try:
            m = json.loads(manifest.read_text())
            name = m.get("name", "")
            if name.startswith("__MSG_"):
                loc = manifest.parent / "_locales" / m.get("default_locale", "en") / "messages.json"
                name = json.loads(loc.read_text())[name[6:-2]]["message"]
        except (OSError, ValueError, KeyError):
            continue
        out.append({"profile": ext.parent.parent.name, "id": ext.name, "name": name, "version": str(m.get("version", ""))})
    return out


def main() -> None:
    print(json.dumps({
        "host": "mac",
        "collected": int(time.time()),
        "os": {"name": "macOS", "version": platform.mac_ver()[0], "arch": platform.machine()},
        "apps": apps(),
        "brew": {"formula": brew_formulae(), "cask": brew_casks()},
        "browser_extensions": browser_extensions(),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
