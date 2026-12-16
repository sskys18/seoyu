import json

import pytest

from ops import upstreams


@pytest.mark.parametrize("drift", ["none", "tag", "engine", "integrity", "origin"])
def test_external_release_pair(monkeypatch, drift):
    pins = json.loads(upstreams.PINS.read_text())
    way, code = pins["gajae-way"], pins["gajae-code"]

    def refs(command, **kwargs):
        assert command[-2:] == [upstreams.WAY, "refs/tags/v" + way["version"]]
        return (
            ("0" * 40 if drift == "tag" else way["commit"]) + "\t" + command[-1] + "\n"
        )

    def metadata(url):
        if url.startswith("https://raw.githubusercontent.com/"):
            assert way["commit"] in url
            return {
                "gjc": {"version": "99.0.0" if drift == "engine" else code["version"]}
            }
        assert url == upstreams.CODE + "/" + code["version"]
        return {
            "version": code["version"],
            "name": "gajae-code",
            "repository": {
                "url": "invalid"
                if drift == "origin"
                else "git+https://github.com/Yeachan-Heo/gajae-code.git"
            },
            "dist": {
                "integrity": "invalid" if drift == "integrity" else code["integrity"]
            },
        }

    monkeypatch.setattr(upstreams.subprocess, "check_output", refs)
    monkeypatch.setattr(upstreams, "metadata", metadata)
    if drift == "none":
        upstreams.verify(pins)
    else:
        with pytest.raises(ValueError):
            upstreams.verify(pins)
