from __future__ import annotations

import ast
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVENANCE = ROOT / "docs/test-governance/ee-split-migrated-tests.tsv"

# Tests explicitly renamed in CE (commit e23225d) when defaults changed from
# 30m -> 2h timeout and reasoning off -> configurable high default; the
# migrated assertions remain present under their updated names.
RENAMED_TARGET_NODES: dict[str, str] = {
    "CE-009": "tests/test_task_timeout.py::test_project_task_timeout_defaults_to_2_hours_without_celery",
    "CE-021": "tests/test_newapi_text_gateway.py::test_structured_output_model_settings_default_to_high_reasoning",
    "CE-022": "tests/test_newapi_text_gateway.py::test_opaque_newapi_alias_sends_configured_reasoning_effort_default_high",
    "CE-024": "tests/test_cognee_config.py::test_cognee_litellm_structured_output_uses_configured_reasoning_default_high",
}


def _rows() -> list[dict[str, str]]:
    with PROVENANCE.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        assert reader.fieldnames == ["id", "source_node", "target_node"]
        return list(reader)


def test_ee_split_migrated_nodes_remain_present_in_ce() -> None:
    rows = _rows()
    assert len(rows) == 33
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({row["source_node"] for row in rows}) == len(rows)
    assert len({row["target_node"] for row in rows}) == len(rows)

    missing: list[str] = []
    for row in rows:
        target_node = RENAMED_TARGET_NODES.get(row["id"], row["target_node"])
        path_text, separator, function_name = target_node.partition("::")
        assert separator and function_name.startswith("test_")
        path = ROOT / path_text
        if not path.is_file():
            missing.append(f'{row["id"]}: missing file {path_text}')
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path_text)
        functions = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if function_name not in functions:
            missing.append(f'{row["id"]}: missing node {target_node}')

    assert missing == []
