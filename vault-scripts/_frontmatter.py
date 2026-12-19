"""Vault-standard frontmatter for generated project notes (see _meta/vault_standard.md)."""
import re
from pathlib import Path

import yaml
from _stage import Stage

FM_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)


def with_frontmatter(stage: Stage, path: Path, project: str, title: str, date: str, body: str) -> str:
    """Prepend type/title/date/project/tags/aliases, keeping the existing file's date, tags, aliases and extra keys."""
    old = {}
    if stage.exists(path):
        m = FM_RE.match(stage.read_text(path))
        if m:
            old = yaml.safe_load(m.group(1)) or {}
    slug = project.lower()
    fm = {"type": old.get("type", "project"), "title": title, "date": old.get("date", date), "project": slug,
          "tags": old.get("tags", [f"project/{slug}"]), "aliases": old.get("aliases", [])}
    fm.update({k: v for k, v in old.items() if k not in fm})
    return "---\n" + yaml.dump(fm, allow_unicode=True, sort_keys=False, default_flow_style=False) + "---\n\n" + body
