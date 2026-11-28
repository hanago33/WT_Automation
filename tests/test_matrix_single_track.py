# encoding: utf-8
"""Tests verifying single-track matrix expansion in production modules.

Production path uses mup_matrix_expander exclusively.
mup_matrix_expand_alt is a standalone analysis/reconciliation tool and MUST NOT
be imported by any production entrypoint modules (run_chain / Excel / Launcher).
"""
import ast
from pathlib import Path
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# 生产入口与核心编排模块（必须严格单轨使用 mup_matrix_expander，禁止引用 mup_matrix_expand_alt）
PRODUCTION_MODULES = [
    "mup_excel_build.py",
    "mup_excel_synth.py",
    "mup_excel_export_p1.py",
    "mup_offline_export.py",
    "WT_Launcher.py",
    "mup_project_excel_fill.py",
    "mup_folder_scan.py",
]

CORE_MATRIX_PRODUCERS = [
    "mup_excel_build.py",
    "mup_excel_synth.py",
    "mup_excel_export_p1.py",
    "mup_offline_export.py",
]


def _extract_imported_modules(py_file_path: Path) -> set[str]:
    """Parse python source with AST and extract imported top-level module names."""
    content = py_file_path.read_text(encoding="utf-8")
    tree = ast.parse(content, filename=str(py_file_path))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    return imported


@pytest.mark.parametrize("mod_name", PRODUCTION_MODULES)
def test_production_modules_do_not_import_alt_expander(mod_name):
    """断言生产入口模块不 import mup_matrix_expand_alt（纯 AST 检查文件路径，免重依赖）。"""
    path = REPO_ROOT / mod_name
    assert path.exists(), f"Module {mod_name} does not exist at {path}"
    imported = _extract_imported_modules(path)
    assert "mup_matrix_expand_alt" not in imported, (
        f"{mod_name} imports mup_matrix_expand_alt, but production must only use mup_matrix_expander"
    )


@pytest.mark.parametrize("mod_name", CORE_MATRIX_PRODUCERS)
def test_core_production_modules_import_standard_expander(mod_name):
    """断言核心生产矩阵展开入口显式使用 mup_matrix_expander。"""
    path = REPO_ROOT / mod_name
    assert path.exists(), f"Module {mod_name} does not exist at {path}"
    imported = _extract_imported_modules(path)
    assert "mup_matrix_expander" in imported, (
        f"Expected {mod_name} to import standard mup_matrix_expander, got: {imported}"
    )
