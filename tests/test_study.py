import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "oci-gajaeway" / "ops" / "study.py"
STUDY_PATH = Path("Efforts/On/Rust-Quant-Crypto")


def git(vault, *args, day):
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = f"{day}T12:00:00+09:00"
    env["GIT_COMMITTER_DATE"] = f"{day}T12:00:00+09:00"
    subprocess.run(["git", *args], cwd=vault, check=True, capture_output=True, env=env)


def note(study_id, order, title, checklist, requires=(), track="cs", reviews=None):
    requires_value = "[" + ", ".join(requires) + "]"
    reviews = reviews or ("- [ ] 1차 복습\n- [ ] 2차 복습")
    return (
        "---\n"
        f"title: {study_id} {title}\n"
        f"study_id: {study_id}\n"
        f"study_order: {order}\n"
        f"study_track: {track}\n"
        f"requires: {requires_value}\n"
        "---\n\n"
        f"# {study_id} {title}\n\n"
        "## 목표\n\n목표\n\n"
        "## 체크리스트\n"
        "```markdown\n"
        "- [x] fenced example must not count\n"
        "```\n"
        f"{checklist}\n\n"
        "## 복습\n"
        f"{reviews}\n\n"
        "## 메모\n"
    )


@pytest.fixture
def study_vault(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=vault, check=True)
    subprocess.run(["git", "config", "user.email", "study@example.test"], cwd=vault, check=True)
    subprocess.run(["git", "config", "user.name", "Study Test"], cwd=vault, check=True)
    study = vault / STUDY_PATH
    study.mkdir(parents=True)

    initial = {
        "L00": note("L00", 0, "잠금 기초", "- [x] 잠금 항목 하나\n- [x] 잠금 항목 둘\n- [ ] 잠금 항목 셋", ("L02",)),
        "L01": note(
            "L01", 1, "Rust 기초",
            "- [x] 첫 번째 항목\n- [ ] 두 번째 항목\n- [ ] 세 번째 항목\n- [ ] 네 번째 항목\n- [ ] 다섯 번째 항목",
        ),
        "L02": note("L02", 2, "자료구조", "- [ ] 자료구조 항목 하나\n- [ ] 자료구조 항목 둘", ("L01",)),
        "L03": note("L03", 3, "알고리즘", "- [x] 알고리즘 항목 하나\n- [x] 알고리즘 항목 둘",
                    reviews="- [x] 1차 복습\n- [ ] 2차 복습"),
        "L06": note("L06", 6, "추가 알고리즘", "- [x] 추가 항목 하나\n- [x] 추가 항목 둘\n- [x] 추가 항목 셋"),
    }
    for study_id, content in initial.items():
        (study / f"{study_id}.md").write_text(content, encoding="utf-8")
    git(vault, "add", "-A", day="2026-09-01")
    git(vault, "commit", "-q", "-m", "initial study notes", day="2026-09-01")

    (study / "L04.md").write_text(
        note("L04", 4, "통계", "- [x] 통계 항목", reviews="- [x] 1차 복습\n- [ ] 2차 복습"),
        encoding="utf-8",
    )
    (study / "L05.md").write_text(
        note("L05", 5, "선형대수", "- [x] 선형대수 항목"), encoding="utf-8"
    )
    git(vault, "add", "-A", day="2026-10-20")
    git(vault, "commit", "-q", "-m", "add recent notes", day="2026-10-20")

    l01 = study / "L01.md"
    l01.write_text(
        l01.read_text(encoding="utf-8").replace("- [ ] 두 번째 항목", "- [x] 두 번째 항목"),
        encoding="utf-8",
    )
    git(vault, "add", str(STUDY_PATH / "L01.md"), day="2026-11-05")
    git(vault, "commit", "-q", "-m", "tick a study item", day="2026-11-05")
    return vault


def run_study(vault, today):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(vault), "--today", today],
        capture_output=True,
        text=True,
        check=False,
    )


def test_brief_counts_progress_selects_open_level_and_reports_reviews_and_stall(study_vault):
    result = run_study(study_vault, "2026-11-12")
    assert result.returncode == 0, result.stderr
    message = result.stdout
    assert "[Study] 전체 진행 11/17 (65%)" in message
    assert "• 현재 단계: L01 Rust 기초 (2/5)" in message
    assert "  - 세 번째 항목\n  - 네 번째 항목\n  - 다섯 번째 항목" in message
    assert "fenced example must not count" not in message
    assert "• 현재 단계: L02 자료구조" not in message
    assert "• 마지막 학습 변경: 7일 전 (2026-11-05)" in message
    assert "• 학습 정체: 7일 동안 변경 없음" in message
    assert "복습 due: L06 추가 알고리즘 (1차)" in message
    assert "복습 due: L03 알고리즘 (2차)" in message
    assert "복습 due: L06 추가 알고리즘 (2차)" not in message
    assert "복습 due: L04 통계 (2차)" not in message


def test_sunday_weekly_section_compares_head_with_commit_before_seven_days(study_vault):
    result = run_study(study_vault, "2026-11-08")
    assert result.returncode == 0, result.stderr
    message = result.stdout
    assert "주간 학습 (최근 7일)" in message
    assert "• L01 Rust 기초: 두 번째 항목" in message
    assert "• L01 Rust 기초: 첫 번째 항목" not in message


def test_missing_study_folder_exits_nonzero_with_clear_error(tmp_path):
    result = run_study(tmp_path / "empty-vault", "2026-11-10")
    assert result.returncode != 0
    assert "study folder not found" in result.stderr
