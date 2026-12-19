"""The Daily report level choice must run under macOS /bin/bash 3.2, which launchd uses."""
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "auto_daily.sh"
BASH = "/bin/bash"


def level_block():
    text = SCRIPT.read_text()
    match = re.search(r"^\s*REPORT_LEVEL=\n.*?esac\n", text, re.S | re.M)
    assert match, "level selection block missing"
    return match.group(0)


def test_no_case_inside_command_substitution():
    # bash 3.2 cannot parse `$(case ... pattern) ...;; esac)`; it broke the 2026-12-08 Daily send
    assert not re.search(r"\$\(\s*case\b", SCRIPT.read_text())


@pytest.mark.skipif(not Path(BASH).exists(), reason="system bash absent")
@pytest.mark.parametrize("title, level", [
    ("[데일리] 12/08", ""),
    ("[데일리] 12/08 · critical", "critical"),
    ("Daily 실패 12/08", "critical"),
])
def test_level_selection_runs_under_system_bash(title, level):
    code = 'REPORT_TITLE="$1"\n' + level_block() + 'printf %s "$REPORT_LEVEL"'
    result = subprocess.run([BASH, "-c", code, "_", title], capture_output=True, text=True)
    assert result.returncode == 0 and result.stderr == ""
    assert result.stdout == level
