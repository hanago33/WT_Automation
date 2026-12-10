# encoding: utf-8
"""打包前运行依赖自检：扫描 import 闭包，确认 payload 不缺本地模块、解释器不缺三方包。

用法（内网仓库根）：
    python installer\\检查运行依赖.py
    python installer\\检查运行依赖.py --app <源码快照目录> --python <解释器 exe>

默认检查 installer\\payload\\app，解释器用 installer\\payload\\python311\\python.exe
（与安装包内运行环境一致）；payload 不在时直接报错，提示先跑准备payload.py。

两类缺口分开报：
  · 本地模块缺失：快照里有 `import wt_xxx`，但整个快照里都没有 wt_xxx.py，
    而仓库里有——典型成因是模块没纳入 git，`准备payload.py`（只取跟踪文件）漏包。
  · 三方包缺失：目标解释器 `importlib.util.find_spec` 找不到模块。

本地模块按“快照任意目录存在同名 .py 或包”认，避免把 tools\\generic_flow 这类
以自身目录为工作目录的兄弟模块误报成三方缺失。

实现只做 AST 解析 + find_spec，不 import 业务模块，不产生 __pycache__。
返回码：0 = 通过；1 = 有缺失；2 = 参数/环境错误。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_APP = os.path.join(REPO, "installer", "payload", "app")
DEFAULT_PYTHON = os.path.join(REPO, "installer", "payload", "python311", "python.exe")

SKIP_DIRS = {"__pycache__", ".git", "node_modules", "tests", "release_out", "dist"}
# 这些顶层名不是“包”，不参与 find_spec（__future__ 等由编译器处理）。
IGNORED = {"__future__", "__main__"}
# 可选回退依赖：代码在 try/except ImportError 里用，缺了不影响启动。
OPTIONAL = {
    "fuzzywuzzy": "wt_flow_locator 的旧回退，主路径已改 rapidfuzz",
}

_PROBE = r"""
import importlib.util, json, sys
names = json.loads(sys.argv[1])
missing = []
for name in names:
    try:
        if importlib.util.find_spec(name) is None:
            missing.append(name)
    except (ImportError, ValueError, AttributeError):
        missing.append(name)
print(json.dumps(missing, ensure_ascii=False))
"""


def _iter_py_files(root: str):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name.lower().endswith(".py"):
                yield os.path.join(base, name)


def _module_names(root: str) -> set[str]:
    """快照里所有可作为模块名的东西：.py 文件名 + 含 __init__.py 的目录名。"""
    found: set[str] = set()
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if base != root and "__init__.py" in files:
            found.add(os.path.basename(base))
        for name in files:
            if name.lower().endswith(".py"):
                found.add(name[:-3])
    return found


def _imports_of(path: str) -> set[str]:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            tree = ast.parse(handle.read(), filename=path)
    except (OSError, SyntaxError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:          # 相对导入只在包内，不是三方依赖
                continue
            if node.module:
                names.add(node.module.split(".", 1)[0])
    return names


def _probe_python(python: str, names: list[str]) -> list[str]:
    out = subprocess.run(
        [python, "-I", "-c", _PROBE, json.dumps(sorted(names))],
        capture_output=True, text=True, encoding="utf-8", timeout=180,
    )
    if out.returncode != 0:
        raise RuntimeError("解释器探测失败（{}）：{}".format(
            python, (out.stderr or "").strip()[-500:]))
    return json.loads(out.stdout.strip() or "[]")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="打包前运行依赖自检")
    parser.add_argument("--app", default=DEFAULT_APP, help="源码快照目录（默认 payload/app）")
    parser.add_argument("--python", default=DEFAULT_PYTHON,
                        help="目标解释器（默认 payload/python311/python.exe）")
    args = parser.parse_args(argv)

    app_root = os.path.abspath(args.app)
    if not os.path.isdir(app_root):
        print("[ERROR] 快照目录不存在：{}".format(app_root))
        print("        先运行 installer\\准备payload.py，或显式 --app <目录>")
        return 2
    python = args.python if os.path.isfile(args.python) else sys.executable
    print("快照目录：{}".format(app_root))
    print("解释器  ：{}".format(python))
    if python != os.path.abspath(args.python):
        print("[WARN] 目标解释器不存在（{}），已退回当前解释器；"
              "结论不代表安装包内环境".format(args.python))

    app_modules = _module_names(app_root)
    # 仓库里有、快照里没有的本地模块 = 被“只取 git 跟踪文件”漏掉的模块。
    repo_modules = _module_names(REPO)

    imported: set[str] = set()
    for path in _iter_py_files(app_root):
        imported |= _imports_of(path)
    imported -= IGNORED

    missing_local = sorted(
        name for name in imported
        if name not in app_modules and name in repo_modules)

    candidates = sorted(
        name for name in imported
        if name not in app_modules and name not in repo_modules
        and name not in OPTIONAL)

    try:
        missing_third = _probe_python(python, candidates)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print("[ERROR] {}".format(exc))
        return 2

    print("\n快照模块名：{} 个；import 顶层名：{} 个".format(
        len(app_modules), len(imported)))
    if missing_local:
        print("\n[FAIL] 快照缺少本地模块（仓库有、payload 没有，通常是未纳入 git）：")
        for name in missing_local:
            print("  - {}.py".format(name))
    if missing_third:
        print("\n[FAIL] 目标解释器缺少三方包：")
        for name in missing_third:
            print("  - {}".format(name))

    if missing_local or missing_third:
        print("\nRESULT: FAIL")
        return 1
    print("\nRESULT: PASS（本地模块与三方依赖齐全）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
