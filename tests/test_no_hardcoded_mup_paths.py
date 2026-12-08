# -*- coding: utf-8 -*-
"""仓库级扫描：产品与测试源码不得硬编码本机个人路径 / 盘符 MUP 路径。"""

from __future__ import annotations

import pathlib
import re

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    "release_out",
    "_dispatch",
    "_verify_out",
    "docs",
}

_GENERATED_COPY_DIR_PREFIXES = ("内网交付_", "内网修复_")
_NUMBERED_OUT_DIR_RE = re.compile(r"^\d{2}_")

# 真实金样 vault 路径，已有 skipif 守卫；删掉会废掉这 7 个测试
_GOLDEN_FIXTURE_FILES = {
    "test_mup_context_db.py",
    "test_mup_excel_export_p1.py",
    "test_mup_excel_synth.py",
    "test_mup_matrix_expander.py",
    "test_mup_matrix_expand_alt.py",
    "test_mup_offline_export.py",
    "test_mup_vault_export.py",
}

# 用拼接避开本文件字面量自命中
_FORBIDDEN_PATTERNS = (
    "H:" + "/ProgramData/Meteodyn",
    "H:" + "\\ProgramData",
    "C:" + "/Users/",
)


def _should_skip_parts(parts: tuple[str, ...]) -> bool:
    dir_parts = parts[:-1]
    if set(parts) & SKIP_DIRS:
        return True
    if any(p.startswith(_GENERATED_COPY_DIR_PREFIXES) for p in dir_parts):
        return True
    if any(_NUMBERED_OUT_DIR_RE.match(p) for p in dir_parts):
        return True
    if len(parts) >= 2 and parts[0] == "tests" and parts[-1] in _GOLDEN_FIXTURE_FILES:
        return True
    return False


def _iter_source_files():
    for path in sorted(BASE_DIR.rglob("*.py")):
        parts = path.relative_to(BASE_DIR).parts
        if _should_skip_parts(parts):
            continue
        yield path


def test_no_hardcoded_local_mup_or_user_paths():
    hits: list[str] = []
    for path in _iter_source_files():
        rel = path.relative_to(BASE_DIR).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for pat in _FORBIDDEN_PATTERNS:
                if pat in line:
                    hits.append(f"{rel}:{lineno}: 命中 {pat!r}")
    assert not hits, "发现本机硬编码路径:\n" + "\n".join(hits)
