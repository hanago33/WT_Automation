#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布包「调用方-被调方同包」自检脚本。

扫描 `WT_Launcher.py` 中所有 `import mup_xxx` / `from mup_xxx import ...`
（含顶层与函数内延迟导入），断言：
1. 每个被导入的 `mup_*.py` 模块均存在于待打包文件集合 / 发布包中；
2. 每个模块内均真实定义了调用方引用的全部符号（如 `mup_roughness_import.list_index_files`）；
3. 包内每个 `mup_*.py` 顶层依赖的本地 `mup_*` / `wt_*` 模块同样存在于包内，
   确保解压到空目录时也能独立 `import`（不因缺传递依赖报 `ModuleNotFoundError`）。

用法：
  python check_release.py                          # 检查 release_out/ 下最新发布包
  python check_release.py release_out/发布包_xxx.zip
  python check_release.py path/to/extracted_dir --repo .
"""

from __future__ import annotations

import argparse
import ast
import glob
import os
import sys
import zipfile
from typing import Callable, Iterable, Optional


def _top_level_local_imports(source: str) -> set[str]:
    """Extract module names imported at module top-level (tree.body)."""
    tree = ast.parse(source)
    mods: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            mods.add(node.module.split(".", 1)[0])
    return mods


def extract_launcher_top_level_mup_modules(launcher_source: str) -> set[str]:
    """Return all ``mup_*`` module names imported at top-level of WT_Launcher.py."""
    return {m for m in _top_level_local_imports(launcher_source) if m.startswith("mup_")}


def collect_transitive_local_deps(
    repo: str,
    root_modules: Iterable[str],
    prefixes: tuple[str, ...] = ("mup_", "wt_"),
) -> set[str]:
    """Collect transitive top-level local ``<mod>.py`` relative paths for root modules."""
    seen: set[str] = set()
    queue = [m[:-3] if m.endswith(".py") else m for m in root_modules]
    result: set[str] = set()
    while queue:
        mod = queue.pop(0)
        if mod in seen:
            continue
        seen.add(mod)
        py_rel = f"{mod}.py"
        py_abs = os.path.join(repo, py_rel)
        if not os.path.isfile(py_abs):
            continue
        result.add(py_rel)
        with open(py_abs, encoding="utf-8") as fh:
            src = fh.read()
        for dep in sorted(_top_level_local_imports(src)):
            if dep.startswith(prefixes) and dep not in seen:
                if os.path.isfile(os.path.join(repo, f"{dep}.py")):
                    queue.append(dep)
    return result


def extract_launcher_mup_references(launcher_source: str) -> dict[str, set[str]]:
    """Scan all ``mup_*`` imports and accessed symbols in WT_Launcher.py.

    Tracks module aliases per lexical scope (module / class / function) so that
    both top-level imports and lazy imports inside functions (e.g.
    ``import mup_roughness_import as mri`` followed by ``mri.list_index_files``)
    are captured accurately.
    """
    tree = ast.parse(launcher_source)
    refs: dict[str, set[str]] = {}

    class _ScopeVisitor(ast.NodeVisitor):
        def __init__(self, env: Optional[dict[str, tuple[str, str]]] = None):
            self.env: dict[str, tuple[str, str]] = dict(env or {})

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                mod = alias.name.split(".", 1)[0]
                if mod.startswith("mup_"):
                    bound = alias.asname or mod
                    self.env[bound] = ("mod", mod)
                    refs.setdefault(mod, set())

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module and node.level == 0:
                mod = node.module.split(".", 1)[0]
                if mod.startswith("mup_"):
                    refs.setdefault(mod, set())
                    for alias in node.names:
                        if alias.name != "*":
                            refs[mod].add(alias.name)
                            bound = alias.asname or alias.name
                            self.env[bound] = ("sym", mod)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if isinstance(node.value, ast.Name):
                binding = self.env.get(node.value.id)
                if binding and binding[0] == "mod":
                    refs.setdefault(binding[1], set()).add(node.attr)
            self.generic_visit(node)

        def _visit_child_scope(self, body: list[ast.stmt]) -> None:
            child = _ScopeVisitor(self.env)
            for stmt in body:
                child.visit(stmt)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            for dec in node.decorator_list:
                self.visit(dec)
            child = _ScopeVisitor(self.env)
            for arg in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
            ):
                child.env.pop(arg.arg, None)
            if node.args.vararg:
                child.env.pop(node.args.vararg.arg, None)
            if node.args.kwarg:
                child.env.pop(node.args.kwarg.arg, None)
            for stmt in node.body:
                child.visit(stmt)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.visit_FunctionDef(node)  # type: ignore[arg-type]

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            for dec in node.decorator_list:
                self.visit(dec)
            for base in node.bases:
                self.visit(base)
            self._visit_child_scope(node.body)

    _ScopeVisitor().visit(tree)
    return refs


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)


def _extract_all_literals(value: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        for elt in value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                names.add(elt.value)
    return names


def extract_defined_symbols(module_source: str) -> set[str]:
    """Collect module-level symbols defined in a Python source file."""
    tree = ast.parse(module_source)
    syms: set[str] = set()
    has_getattr = False
    all_literals: set[str] = set()

    def _walk_stmts(stmts: list[ast.stmt]) -> None:
        nonlocal has_getattr
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                syms.add(stmt.name)
                if stmt.name == "__getattr__":
                    has_getattr = True
            elif isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    _collect_target_names(tgt, syms)
                    if isinstance(tgt, ast.Name) and tgt.id == "__all__":
                        all_literals.update(_extract_all_literals(stmt.value))
            elif isinstance(stmt, ast.AnnAssign):
                _collect_target_names(stmt.target, syms)
                if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__" and stmt.value:
                    all_literals.update(_extract_all_literals(stmt.value))
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    syms.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    syms.add(alias.asname or alias.name)
            elif isinstance(stmt, ast.If):
                _walk_stmts(stmt.body)
                _walk_stmts(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                _walk_stmts(stmt.body)
                for handler in stmt.handlers:
                    _walk_stmts(handler.body)
                _walk_stmts(stmt.orelse)
                _walk_stmts(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)):
                _walk_stmts(stmt.body)

    _walk_stmts(tree.body)
    if has_getattr:
        syms.update(all_literals)
    return syms


def check_caller_callee_bundle(
    read_text_fn: Callable[[str], str],
    available_files: Iterable[str],
    launcher_rel: str = "WT_Launcher.py",
    fallback_launcher_source: Optional[str] = None,
) -> tuple[bool, list[str], dict[str, object]]:
    """Verify every ``mup_*`` module & symbol referenced by WT_Launcher is bundled.

    Also verifies that every bundled ``mup_*.py`` has its top-level local
    ``mup_*`` / ``wt_*`` dependencies bundled so the package is import-complete.
    """
    normalized = {p.replace("\\", "/").lstrip("./") for p in available_files}
    errors: list[str] = []

    launcher_in_bundle = launcher_rel in normalized
    if launcher_in_bundle:
        launcher_source = read_text_fn(launcher_rel)
    elif fallback_launcher_source is not None:
        launcher_source = fallback_launcher_source
    else:
        return (
            False,
            [f"缺少调用方入口 {launcher_rel}（且未提供仓库回退路径）"],
            {
                "launcher_in_bundle": False,
                "modules_checked": 0,
                "symbols_checked": 0,
                "transitive_deps_checked": 0,
            },
        )

    refs = extract_launcher_mup_references(launcher_source)
    symbols_checked = 0
    for mod, syms in sorted(refs.items()):
        mod_rel = f"{mod}.py"
        if mod_rel not in normalized:
            errors.append(f"缺少被调模块 {mod_rel}（WT_Launcher.py 中存在 import）")
            continue
        mod_source = read_text_fn(mod_rel)
        defined = extract_defined_symbols(mod_source)
        for sym in sorted(syms):
            symbols_checked += 1
            if sym not in defined:
                errors.append(f"模块 {mod_rel} 缺少被调用符号 {sym}")

    # Verify top-level local mup_*/wt_* dependencies of all bundled mup_*.py files
    bundled_mups = sorted(p for p in normalized if "/" not in p and p.startswith("mup_") and p.endswith(".py"))
    dep_checks = 0
    for mod_rel in bundled_mups:
        src = read_text_fn(mod_rel)
        for dep in sorted(_top_level_local_imports(src)):
            if dep.startswith(("mup_", "wt_")):
                dep_rel = f"{dep}.py"
                dep_checks += 1
                if dep_rel not in normalized:
                    errors.append(f"模块 {mod_rel} 顶层依赖 {dep_rel} 未入包")

    summary: dict[str, object] = {
        "launcher_in_bundle": launcher_in_bundle,
        "modules_checked": len(refs),
        "symbols_checked": symbols_checked,
        "transitive_deps_checked": dep_checks,
    }
    return (len(errors) == 0, errors, summary)


def format_check_report(
    ok: bool,
    errors: list[str],
    summary: dict[str, object],
) -> str:
    """Format a concise human-readable report for terminal output and 清单.txt."""
    status = "PASS" if ok else "FAIL"
    launcher_pos = "包内" if summary.get("launcher_in_bundle") else "仓库基准"
    lines = [
        f"「调用方-被调方同包」检查结果：{status}",
        (
            f"  检查范围：WT_Launcher.py（{launcher_pos}）"
            f" -> {summary.get('modules_checked', 0)} 个 mup_* 模块、"
            f"{summary.get('symbols_checked', 0)} 个符号引用、"
            f"{summary.get('transitive_deps_checked', 0)} 条顶层本地依赖"
        ),
    ]
    if errors:
        lines.append(f"  失败项（{len(errors)} 个）：")
        for err in errors:
            lines.append(f"    - {err}")
    return "\n".join(lines)


def check_zip(
    zip_path: str,
    repo_root: Optional[str] = None,
) -> tuple[bool, list[str], dict[str, object]]:
    """Run caller-callee bundle verification against a release .zip archive."""
    fallback_src: Optional[str] = None
    if repo_root:
        launcher_abs = os.path.join(repo_root, "WT_Launcher.py")
        if os.path.isfile(launcher_abs):
            with open(launcher_abs, encoding="utf-8") as fh:
                fallback_src = fh.read()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())

        def _read(rel: str) -> str:
            return zf.read(rel).decode("utf-8")

        return check_caller_callee_bundle(_read, names, fallback_launcher_source=fallback_src)


def check_directory(
    dir_path: str,
    repo_root: Optional[str] = None,
) -> tuple[bool, list[str], dict[str, object]]:
    """Run caller-callee bundle verification against an extracted release directory."""
    fallback_src: Optional[str] = None
    if repo_root:
        launcher_abs = os.path.join(repo_root, "WT_Launcher.py")
        if os.path.isfile(launcher_abs):
            with open(launcher_abs, encoding="utf-8") as fh:
                fallback_src = fh.read()

    available: set[str] = set()
    for root, _, files in os.walk(dir_path):
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, dir_path).replace("\\", "/")
            available.add(rel)

    def _read(rel: str) -> str:
        with open(os.path.join(dir_path, rel), encoding="utf-8") as fh:
            return fh.read()

    return check_caller_callee_bundle(_read, available, fallback_launcher_source=fallback_src)


def _find_latest_release_zip(repo_root: str) -> Optional[str]:
    release_dir = os.path.join(repo_root, "release_out")
    if not os.path.isdir(release_dir):
        return None
    candidates = sorted(
        glob.glob(os.path.join(release_dir, "发布包_*.zip"))
        + glob.glob(os.path.join(release_dir, "全量包_*.zip")),
        key=os.path.getmtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="校验发布包中 WT_Launcher.py 与被调用 mup_* 模块/符号是否同包完备"
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="发布包 .zip 或已解压目录路径（省略时自动选取 release_out/ 最新包）",
    )
    parser.add_argument(
        "--repo",
        default=os.path.dirname(os.path.abspath(__file__)),
        help="仓库根目录（当增量包不含 WT_Launcher.py 时用于读取调用方源码）",
    )
    args = parser.parse_args(argv)

    target = args.target
    if not target:
        target = _find_latest_release_zip(args.repo)
        if not target:
            print("未找到待校验发布包（请传入 .zip 或目录路径）。", file=sys.stderr)
            return 2
        print(f"自动选中最新包：{target}")

    if os.path.isfile(target) and zipfile.is_zipfile(target):
        ok, errors, summary = check_zip(target, repo_root=args.repo)
    elif os.path.isdir(target):
        ok, errors, summary = check_directory(target, repo_root=args.repo)
    else:
        print(f"目标不存在或非有效的 zip/目录：{target}", file=sys.stderr)
        return 2

    print(format_check_report(ok, errors, summary))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
