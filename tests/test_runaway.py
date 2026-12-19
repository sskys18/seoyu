import importlib.util
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location('runaway', Path(__file__).parent.parent / 'oci-gajaeway/ops/runaway.py')
runaway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runaway)


def fake_proc(tmp_path, pid, name, start_ticks, cmd):
    d = tmp_path / str(pid)
    d.mkdir()
    fields = ['S'] + ['0'] * 18 + [str(start_ticks)]
    (d / 'stat').write_text(f"{pid} ({name}) {' '.join(fields)}\n")
    (d / 'cmdline').write_bytes(cmd.replace(' ', '\0').encode())


def test_only_old_search_commands_are_runaways(tmp_path):
    clk = runaway.CLK
    now = 10_000
    fake_proc(tmp_path, 11, 'grep', (now - 700) * clk, 'grep -r x /')
    fake_proc(tmp_path, 12, 'grep', (now - 60) * clk, 'grep -r y .')
    fake_proc(tmp_path, 13, 'bun', (now - 9000) * clk, 'bun run gateway')
    fake_proc(tmp_path, 14, 'find', (now - 601) * clk, 'find / -name z')
    (tmp_path / 'self').mkdir()
    found = sorted(runaway.runaways(tmp_path, os.getuid(), now))
    assert [(pid, cmd) for pid, _, cmd in found] == [(11, 'grep -r x /'), (14, 'find / -name z')]
    assert all(age > runaway.LIMIT_S for _, age, _ in found)
