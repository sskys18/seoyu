#!/usr/bin/env python3
"""Print a read-only Telegram study brief from the Obsidian vault."""
import argparse
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# BEGIN GENERATED ACE PATHS
ACE_CONTRACT_SHA256 = 'a96fc30ee52ce980b4ead02e89c43efd0ebd81f2a6cd531fec7c5bfb5364e707'
STUDY_REL = Path('Efforts/On/Rust-Quant-Crypto')
# END GENERATED ACE PATHS
SEOUL = ZoneInfo("Asia/Seoul")
CHECKBOX = re.compile(r"^- \[([ xX])\] (.*?)\s*$")
FRONTMATTER_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]*(.*))?$")


@dataclass(frozen=True)
class ChecklistItem:
    text: str
    checked: bool


@dataclass(frozen=True)
class Level:
    path: Path
    study_id: str
    order: int
    track: str
    requires: tuple[str, ...]
    title: str
    items: tuple[ChecklistItem, ...]
    review_items: tuple[ChecklistItem, ...]

    @property
    def done_count(self):
        return sum(item.checked for item in self.items)

    @property
    def is_done(self):
        return bool(self.items) and self.done_count == len(self.items)


def _scalar(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
        if value.startswith("'"):
            value = value.replace("''", "'")
    return value


def parse_frontmatter(text):
    """Read only the study fields and title from a simple YAML frontmatter block."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
    except StopIteration:
        return {}

    fields = {}
    index = 1
    while index < end:
        match = FRONTMATTER_KEY.match(lines[index])
        if not match:
            index += 1
            continue
        key, raw = match.group(1), (match.group(2) or "").strip()
        if key == "requires":
            if raw.startswith("[") and raw.endswith("]"):
                fields[key] = tuple(_scalar(value) for value in raw[1:-1].split(",") if value.strip())
            elif raw:
                fields[key] = (_scalar(raw),)
            else:
                values = []
                next_index = index + 1
                while next_index < end:
                    item = re.match(r"^[ \t]+-\s*(.*?)\s*$", lines[next_index])
                    if item:
                        if item.group(1):
                            values.append(_scalar(item.group(1)))
                        next_index += 1
                    elif not lines[next_index].strip():
                        next_index += 1
                    else:
                        break
                fields[key] = tuple(values)
                index = next_index - 1
        elif key in {"title", "study_id", "study_order", "study_track"}:
            fields[key] = _scalar(raw)
        index += 1
    return fields


def _fence_marker(line):
    match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
    return match.group(1) if match else None


def section_items(text, section_name):
    """Return task items directly under one level-two section, ignoring fenced code."""
    lines = text.splitlines()
    heading = re.compile(rf"^## {re.escape(section_name)}\s*$")
    start = next((index + 1 for index, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return ()

    items = []
    fence_char = None
    fence_size = 0
    for line in lines[start:]:
        marker = _fence_marker(line)
        if fence_char is not None:
            if marker and marker[0] == fence_char and len(marker) >= fence_size:
                fence_char = None
                fence_size = 0
            continue
        if re.match(r"^## ", line):
            break
        if marker:
            fence_char, fence_size = marker[0], len(marker)
            continue
        match = CHECKBOX.match(line)
        if match:
            items.append(ChecklistItem(match.group(2), match.group(1).lower() == "x"))
    return tuple(items)


def _title(fields, text, study_id):
    if fields.get("title"):
        return fields["title"]
    for line in text.splitlines():
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            return match.group(1)
    return study_id


def load_levels(study_dir):
    if not study_dir.is_dir():
        raise RuntimeError(f"study folder not found: {study_dir}")

    levels = []
    for path in sorted(study_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        fields = parse_frontmatter(text)
        if not fields.get("study_id"):
            continue
        missing = [key for key in ("study_order", "study_track", "requires") if key not in fields]
        if missing:
            raise RuntimeError(f"{path}: missing frontmatter field(s): {', '.join(missing)}")
        try:
            order = int(fields["study_order"])
        except ValueError as error:
            raise RuntimeError(f"{path}: study_order must be an integer") from error
        study_id = fields["study_id"]
        levels.append(Level(
            path=path,
            study_id=study_id,
            order=order,
            track=fields["study_track"],
            requires=fields["requires"],
            title=_title(fields, text, study_id),
            items=section_items(text, "체크리스트"),
            review_items=section_items(text, "복습"),
        ))

    if not levels:
        raise RuntimeError(f"no level notes found in {study_dir}")
    ids = [level.study_id for level in levels]
    if len(ids) != len(set(ids)):
        raise RuntimeError(f"duplicate study_id in {study_dir}")
    return sorted(levels, key=lambda level: (level.order, level.study_id, level.path.name))


def git(root, *args):
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def commit_date(root, *pathspec):
    value = git(root, "log", "-1", "--format=%cI", "--", *pathspec)
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(SEOUL).date()
    except ValueError as error:
        raise RuntimeError(f"invalid git commit date: {value}") from error


def _review_status(level, label):
    return next((item.checked for item in level.review_items if item.text == label), False)


def due_reviews(root, levels, today):
    due = []
    for level in levels:
        if not level.is_done:
            continue
        changed = commit_date(root, level.path.relative_to(root).as_posix())
        if changed is None:
            continue
        age = (today - changed).days
        first = _review_status(level, "1차 복습")
        second = _review_status(level, "2차 복습")
        if not first and age >= 30:
            due.append((level, "1차"))
        elif first and not second and age >= 60:
            due.append((level, "2차"))
    return due


def _show_file(root, revision, path):
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{revision}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    return result.stdout


def weekly_ticks(root, levels, today):
    cutoff = today - timedelta(days=7)
    cutoff_arg = f"--before={cutoff.isoformat()}T00:00:00+09:00"
    baseline = git(root, "rev-list", "-1", cutoff_arg, "HEAD")
    found = []
    for level in levels:
        path = level.path.relative_to(root).as_posix()
        current_text = _show_file(root, "HEAD", path)
        if current_text is None:
            continue
        old_text = _show_file(root, baseline, path) if baseline else None
        old_counts = Counter(
            item.text for item in section_items(old_text, "체크리스트") if item.checked
        ) if old_text is not None else Counter()
        for item in section_items(current_text, "체크리스트"):
            if not item.checked:
                continue
            if old_counts[item.text]:
                old_counts[item.text] -= 1
            else:
                found.append((level, item.text))
    return found


def build_message(root, today):
    study_dir = root / STUDY_REL
    levels = load_levels(study_dir)
    total = sum(len(level.items) for level in levels)
    done = sum(level.done_count for level in levels)
    percent = round(done * 100 / total) if total else 0
    done_ids = {level.study_id for level in levels if level.is_done}
    current = next((level for level in levels if not level.is_done and all(
        requirement in done_ids for requirement in level.requires
    )), None)

    lines = [f"[Study] 전체 진행 {done}/{total} ({percent}%)"]
    if current:
        lines.append(f"• 현재 단계: {current.title} ({current.done_count}/{len(current.items)})")
        next_items = [item.text for item in current.items if not item.checked][:3]
        if next_items:
            lines.append("• 다음 할 일:")
            lines.extend(f"  - {item}" for item in next_items)
        else:
            lines.append("• 다음 할 일: 없음")
    else:
        lines.append("• 현재 단계: 열려 있는 미완료 단계 없음")

    changed = commit_date(root, STUDY_REL.as_posix())
    if changed is None:
        lines.append("• 마지막 학습 변경: 커밋 기록 없음")
    else:
        days = (today - changed).days
        lines.append(f"• 마지막 학습 변경: {days}일 전 ({changed.isoformat()})")
        if days >= 7:
            lines.append(f"• 학습 정체: {days}일 동안 변경 없음")

    for level, stage in due_reviews(root, levels, today):
        lines.append(f"복습 due: {level.title} ({stage})")

    if today.weekday() == 6:
        lines.extend(["", "주간 학습 (최근 7일)"])
        weekly = weekly_ticks(root, levels, today)
        if weekly:
            lines.extend(f"• {level.title}: {item}" for level, item in weekly)
        else:
            lines.append("• 체크된 항목 없음")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vault_root", type=Path)
    parser.add_argument("--today", type=date.fromisoformat)
    args = parser.parse_args(argv)
    today = args.today or datetime.now(SEOUL).date()
    try:
        print(build_message(args.vault_root, today))
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"study.py: {error}\n")


if __name__ == "__main__":
    main()
