"""Verify the external runtime pair without installing or running either project."""

import argparse
import json
import re
import subprocess
from pathlib import Path
from urllib.request import urlopen

WAY = "https://github.com/Yeachan-Heo/gajae-way.git"
CODE = "https://registry.npmjs.org/gajae-code"
PINS = Path(__file__).resolve().parents[1] / "config/upstreams.json"


def metadata(url):
    if not url.startswith(
        (
            "https://raw.githubusercontent.com/",
            "https://registry.npmjs.org/",
            "https://api.github.com/",
        )
    ):
        raise ValueError("unexpected metadata host")
    with urlopen(url, timeout=20) as response:
        return json.load(response)


def verify(pins):
    gateway, engine = pins["gajae-way"], pins["gajae-code"]
    for version in (gateway["version"], engine["version"]):
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("invalid upstream version")
    commit = gateway["commit"]
    ref = "refs/tags/v" + gateway["version"]
    if not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("invalid gateway commit")
    result = subprocess.check_output(
        ["git", "ls-remote", "--refs", WAY, ref], text=True, timeout=30
    )
    if result.strip() != f"{commit}\t{ref}":
        raise ValueError("gateway release tag drift")
    package = metadata(
        f"https://raw.githubusercontent.com/Yeachan-Heo/gajae-way/{commit}/packages/gateway/package.json"
    )
    if package["gjc"]["version"] != engine["version"]:
        raise ValueError("gateway requires a different engine")
    published = metadata(f"{CODE}/{engine['version']}")
    if (
        published["name"] != "gajae-code"
        or published["version"] != engine["version"]
        or published["repository"]["url"]
        != "git+https://github.com/Yeachan-Heo/gajae-code.git"
        or not re.fullmatch("sha512-[a-zA-Z0-9+/]{86}==", engine["integrity"])
        or published["dist"]["integrity"] != engine["integrity"]
    ):
        raise ValueError("engine release metadata mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--latest",
        action="store_true",
        help="also report latest upstream versions, never install",
    )
    args = parser.parse_args()
    pins = json.loads(PINS.read_text())
    verify(pins)
    print("Verified pins:", {name: spec["version"] for name, spec in pins.items()})
    if args.latest:
        print(
            "Latest:",
            {
                "gajae-way": metadata(
                    "https://api.github.com/repos/Yeachan-Heo/gajae-way/releases/latest"
                )["tag_name"],
                "gajae-code": metadata(CODE + "/latest")["version"],
            },
        )


if __name__ == "__main__":
    main()
