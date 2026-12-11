# encoding: utf-8
"""内网准备 payload/app：从当前仓库复制安装包所需的源码快照。

用法（在内网仓库根执行）：
    python installer\\准备payload.py
    python installer\\准备payload.py --with-recordings   # 连历史录制快照一起带（+417 MB）

只复制 **git 跟踪** 的文件，避免把未跟踪的截图/验证产物打进安装包。
生成：installer\\payload\\app\\
之后还需要手动放入：
    installer\\payload\\python311\\    <- 内网 D:\\wt_python311 整个目录复制过来
    installer\\payload\\sqlcmd\\       <- msodbcsql*.msi 与 MsSqlCmdLnUtils*.msi
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEST = os.path.join(REPO, "installer", "payload", "app")

# 根目录要带的文件类型
ROOT_EXTS = {".py", ".bat", ".cmd", ".json", ".txt", ".ini", ".robot", ".js", ".md"}
ROOT_EXTRA_FILES = {".graphifyignore", ".gitignore", ".gitattributes"}

# 要带的一级目录
COPY_DIRS = {
    "data",
    "resources",
    "control_maps",
    "image_templates",
    "flow_packages",
    "samples",
    "txt2wtg",
    "tools",
    "website",
    "WT_AUTOMATION_Agent",
}

# 跳过目录（任意层级）
SKIP_DIR_NAMES = {
    "__pycache__", ".git", ".qoder", ".codebuddy", ".workbuddy-ai",
    ".pytest_cache", ".mypy_cache", "graphify-out", "release_out",
    "dist", "build", "logs", "workspace", "history", "node_modules",
}
# uia_tree_dumper 的 bin/obj 是 .NET 编译中间产物，不入包；
# 但 tools/mup_host/bin/MupSendHost.exe 是业务必需的原生程序，必须保留。
SKIP_COMPILE_SUBPATHS = ("uia_tree_dumper/",)
SKIP_COMPILE_DIRS = {"bin", "obj"}
SKIP_DIR_PREFIXES = ("_recon", "_verify", "_dispatch", "_scratch", "_flow_backups",
                     "_flow_originals", "_orca_specs", "_tmp")

# 默认排除的子路径：历史录制快照 417 MB，测试者从零开始用不到。
# 需要一并分发时加参数 --with-recordings。
EXCLUDE_SUBPATHS = {"control_maps/recordings"}

SKIP_FILE_NAMES = {
    "_gui_config.json", "model_profiles.json", "launcher_state.json",
    "flow_editor_startup.signal", "self_heal_store.json",
}
SKIP_FILE_EXTS = {".log", ".pyc", ".pyo", ".tmp", ".bak"}
SKIP_FILE_PREFIXES = ("_tmp_",)

# 业务必需但未纳入版本控制的产物（被各自目录的 .gitignore 忽略）。
# 缺失时给警告，不中断；内网可用 tools/mup_host/build_host.bat 现场编译。
FORCE_INCLUDE = [
    "tools/mup_host/bin/MupSendHost.exe",
]
# 可选的原生工具（缺失会静默降级，不影响启动）
OPTIONAL_INCLUDE = [
    "uia_tree_dumper/uia_tree_dumper/bin/Release/net10.0-windows/uia_tree_dumper.exe",
]


def skipped_dir(name: str) -> bool:
    return name in SKIP_DIR_NAMES or name.startswith(SKIP_DIR_PREFIXES)


def skipped_file(name: str) -> bool:
    if name in SKIP_FILE_NAMES or name.startswith(SKIP_FILE_PREFIXES):
        return True
    return os.path.splitext(name)[1].lower() in SKIP_FILE_EXTS


def tracked_files(repo: str) -> list[str]:
    """返回 git 跟踪的相对路径；非 git 仓库时返回空列表。

    必须带 ``-c core.quotepath=false``：Git 默认会把非 ASCII 路径转义成
    八进制（如 \\346\\234\\254），这里不做转换就会被当成不存在的文件，
    导致中文名源码（启动脚本、中文命名的 .py）静默漏包。
    """
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", repo, "ls-files"],
            capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
        if out.returncode == 0:
            return [p.strip() for p in out.stdout.splitlines() if p.strip()]
        print(f"  [warn] git ls-files exit {out.returncode}: {out.stderr[:200]}")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  [warn] git unavailable: {exc}")
    return []


def should_include(rel: str, with_recordings: bool = False) -> bool:
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    rel_norm = "/".join(parts)
    if not with_recordings:
        if any(rel_norm == p or rel_norm.startswith(p + "/") for p in EXCLUDE_SUBPATHS):
            return False
    name = parts[-1]
    if skipped_file(name):
        return False
    if any(skipped_dir(p) for p in parts[:-1]):
        return False
    # .NET 编译中间产物只在 uia_tree_dumper 下跳过
    if rel_norm.startswith(SKIP_COMPILE_SUBPATHS):
        if any(p in SKIP_COMPILE_DIRS for p in parts[:-1]):
            return False
    if len(parts) == 1:                      # 根目录文件
        ext = os.path.splitext(name)[1].lower()
        return ext in ROOT_EXTS or name in ROOT_EXTRA_FILES
    return parts[0] in COPY_DIRS             # 只带白名单一级目录


def write_manifest(dest: str) -> int:
    """在 payload/app 生成 manifest.sha256（相对路径 + SHA256），供交付/安装后比对。"""
    import hashlib

    lines = []
    for root, _, names in os.walk(dest):
        for n in sorted(names):
            if n == "manifest.sha256":
                continue
            p = os.path.join(root, n)
            rel = os.path.relpath(p, dest).replace("\\", "/")
            with open(p, "rb") as fh:
                h = hashlib.sha256(fh.read()).hexdigest()
            lines.append(f"{h}  {rel}")
    out = os.path.join(dest, "manifest.sha256")
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(lines)


def main() -> int:
    if not os.path.isdir(REPO):
        print(f"repo root not found: {REPO}")
        return 1

    with_recordings = "--with-recordings" in sys.argv
    print(f"repo: {REPO}")
    print(f"dest: {DEST}")
    print(f"recordings included: {with_recordings}")

    files = tracked_files(REPO)
    if not files:
        print("\nERROR: git ls-files returned nothing.")
        print("This script must run inside the git working tree so that only")
        print("version-controlled files enter the installer.")
        return 2

    selected = [p for p in files if should_include(p, with_recordings)]
    skipped = len(files) - len(selected)
    print(f"\ntracked: {len(files)}  selected: {len(selected)}  excluded: {skipped}")
    if not with_recordings:
        print("  (control_maps/recordings excluded; add --with-recordings to include)")

    # 补入未跟踪但业务必需的原生产物
    for extra in FORCE_INCLUDE:
        if extra in selected:
            continue
        if os.path.isfile(os.path.join(REPO, extra.replace("/", os.sep))):
            selected.append(extra)
            print(f"  [required] added untracked: {extra}")
        else:
            print(f"  [WARN] required file missing: {extra}")
            print("         run tools/mup_host/build_host.bat (needs .NET Framework 4.x)")
    for extra in OPTIONAL_INCLUDE:
        if extra in selected:
            continue
        if os.path.isfile(os.path.join(REPO, extra.replace("/", os.sep))):
            selected.append(extra)
            print(f"  [optional] added untracked: {extra}")
        else:
            print(f"  [info] optional native tool not built: {extra}")
            print("         full-tree control capture will fall back to pywinauto walk")

    if os.path.isdir(DEST):
        print("cleaning previous payload/app ...")
        shutil.rmtree(DEST)
    os.makedirs(DEST, exist_ok=True)

    total_files = 0
    total_bytes = 0
    per_top: dict[str, list[int]] = {}

    for rel in selected:
        src = os.path.join(REPO, rel.replace("/", os.sep))
        if not os.path.isfile(src):
            continue
        dst = os.path.join(DEST, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copy2(src, dst)
        except (OSError, shutil.Error) as exc:
            print(f"  [skip] {rel}: {exc}")
            continue
        size = os.path.getsize(dst)
        total_files += 1
        total_bytes += size
        top = rel.split("/")[0] if "/" in rel else "(root)"
        bucket = per_top.setdefault(top, [0, 0])
        bucket[0] += 1
        bucket[1] += size

    print("\n--- payload breakdown ---")
    for top, (cnt, size) in sorted(per_top.items(), key=lambda x: -x[1][1]):
        print(f"  {top:<28} {cnt:>5} files  {size / 1024 / 1024:>8.1f} MB")

    entries = write_manifest(DEST)

    print("\n" + "=" * 60)
    print(f"payload/app ready: {total_files} files, {total_bytes / 1024 / 1024:.1f} MB")
    print(f"manifest.sha256: {entries} entries")
    print("=" * 60)
    print("\nNext steps (manual):")
    print("  1) copy D:\\wt_python311  ->  installer\\payload\\python311\\")
    print("  2) copy sqlcmd MSIs       ->  installer\\payload\\sqlcmd\\")
    print("  3) build installer\\wt_setup.iss with Inno Setup 6")
    return 0


if __name__ == "__main__":
    sys.exit(main())
