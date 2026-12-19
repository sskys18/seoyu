"""The live site navigation follows the Core ACE path contract."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_silverbullet_sections_match_core_paths():
    core = ast.parse((ROOT / "oci-gajaeway/knowledge/vault-pipeline/vault.py").read_text())
    assignment = next(node for node in core.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "ACE_PATHS" for target in node.targets))
    paths = ast.literal_eval(assignment.value.args[0])
    exporter = ast.parse((ROOT / "site/sb_export.py").read_text())
    sections = next(ast.literal_eval(node.value) for node in exporter.body
                    if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "SECTIONS" for target in node.targets))
    expected = [paths["notes"], paths["sources"], paths["sources"] + "/career", paths["maps"],
                paths["on"], paths["daily"], paths["ongoing"], paths["simmering"],
                paths["weekly"], paths["sleeping"]]
    assert [path for path, _ in sections] == expected
