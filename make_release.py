#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成发布包 / 全量包：
  增量发布包：python make_release.py
    只含相对上次同步点(wt_last_sync)的改动，内网日常更新用。
  全量快照包：python make_release.py --full
    含所有已跟踪 + 未跟踪(非忽略)的正式文件，全新内网机首次部署用。

可选参数：
  --base <ref>     指定增量比较基准（默认 wt_last_sync）
  --out-dir <dir>  指定输出目录（默认 <repo>/release_out）
  --no-tag         不更新本地 wt_last_sync 标签（适用于测试或分支预打包）

内网机应用：解压后运行  python apply_release.py <内网仓库根目录>
           （或用 deploy_release.exe 一键解压+覆盖）
"""
from __future__ import annotations

import argparse
import datetime
import os
import shutil
import subprocess
import sys
import zipfile
from typing import Optional

import check_release
import wt_build_info

# 运行时不需要、且可能很大的目录，打包时跳过
# 另排除 AI 工具/IDE 的本地目录（.workbuddy-ai/.codebuddy/.qoder）：与运行无关，
# 且可能含本地会话/记忆记录，不应随发布包外发到内网。
EXCLUDE_TOP_DIRS = {
    ".zcode",
    "dist",
    "release_out",
    ".git",
    "build",
    ".workbuddy-ai",
    ".codebuddy",
    ".qoder",
}

# 需要排除的“目录前缀”（比 EXCLUDE_TOP_DIRS 细一级）。
# docs/06 的论文/汇报 PPTX/DOCX 是本地汇报产物，不属于内网运行代码；
# 它们常处于未跟踪状态，若不排除会被增量包的“未跟踪文件”规则整包带走。
EXCLUDE_PATH_PREFIXES = (
    "docs/06-论文与汇报/",
)

# 同步工具自身不进发布包（避免把 ~5MB 的 exe 反复打包带过去）
# 注意：apply_release.py（仅 1.5KB）仍保留，供内网机使用
EXCLUDE_FILES = {
    "make_release.py",
    "make_release.exe",
    "apply_release.exe",
    "deploy_release.py",
    "deploy_release.exe",
}

# 每次强制打包的核心运行时文件。
# - wt_flow_executor / wt_flow_locator / wt_logging 等是执行器硬依赖；
# - mup_roughness_import.py 被 WT_Launcher 延迟导入，不可再依赖「本次恰好有 diff」才入包。
CORE_RUNTIME_FILES = {
    "wt_flow_executor.py",
    "wt_flow_locator.py",
    "wt_logging.py",
    "wt_log_query.py",
    "wt_simple_options.py",
    "wt_txt_merge_core.py",  # 待修改清单 #5：TXT 合并统一核心
    "wt_ui_state.py",  # 待修改清单 #6：界面状态持久化
    "wt_build_info.py",  # 程序版本指纹：launcher 日志/失败摘要用它区分「哪份代码」
    "wt_splash_ipc.py",  # 开屏动画：父进程零 Qt IPC 辅助
    "wt_splash_screen.py",  # 开屏动画：总控台 --splash-ipc 子进程入口依赖
    "mup_roughness_import.py",
    # 发送/结果拉取的宿主核心：mup_result_fetch / mup_send_console 顶层 import 它。
    # 只改调用方不改它时，增量包会漏掉这个被调方（2026-12-11 发布自检实际拦截）。
    "mup_send_host.py",
}


def _git(repo: str, *args: str) -> list[str]:
    return subprocess.check_output(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo,
        text=True,
        encoding="utf-8",
    ).splitlines()


def top_dir(path: str) -> str:
    return path.split("/", 1)[0].split(os.sep, 1)[0]


def filter_paths(paths: set[str]) -> set[str]:
    return {
        p
        for p in paths
        if top_dir(p) not in EXCLUDE_TOP_DIRS
        and not p.replace("\\", "/").startswith(EXCLUDE_PATH_PREFIXES)
        and os.path.basename(p) not in EXCLUDE_FILES
    }


def _collect_forced_runtime_files(repo: str) -> set[str]:
    """Collect CORE_RUNTIME_FILES + WT_Launcher mup_* imports + transitive local deps."""
    forced: set[str] = set()
    for core in CORE_RUNTIME_FILES:
        if os.path.exists(os.path.join(repo, core)):
            forced.add(core)

    launcher_path = os.path.join(repo, "WT_Launcher.py")
    launcher_mup_mods: set[str] = set()
    if os.path.isfile(launcher_path):
        with open(launcher_path, encoding="utf-8") as fh:
            launcher_src = fh.read()
        # 规则：凡被 WT_Launcher.py 顶层 import（以及函数内延迟 import）的 mup_*.py 一律强制入包
        top_mups = check_release.extract_launcher_top_level_mup_modules(launcher_src)
        all_mups = set(check_release.extract_launcher_mup_references(launcher_src).keys())
        launcher_mup_mods = top_mups | all_mups

    seed_modules = {
        os.path.splitext(f)[0] for f in forced if f.endswith(".py")
    } | launcher_mup_mods
    forced |= check_release.collect_transitive_local_deps(repo, seed_modules)
    return forced


def collect_release_files(
    repo: str,
    full: bool = False,
    sync_ref: str = "wt_last_sync",
) -> tuple[set[str], set[str]]:
    """Return ``(changed, deleted)`` relative paths to include in the release."""
    if full:
        changed = set(_git(repo, "ls-files"))
        changed |= set(_git(repo, "ls-files", "--others", "--exclude-standard"))
        deleted: set[str] = set()
    else:
        changed = set()
        deleted = set()
        # 1) 已提交但未同步的部分（基于上次同步点）
        if (
            subprocess.run(
                ["git", "rev-parse", "--verify", sync_ref],
                cwd=repo,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            for p in _git(repo, "diff", "--name-only", sync_ref, "HEAD"):
                if p:
                    changed.add(p)
            for p in _git(
                repo, "diff", "--name-only", "--diff-filter=D", sync_ref, "HEAD"
            ):
                if p:
                    deleted.add(p)
        # 2) 工作区相对 HEAD 的改动（含未提交修改 / 删除）
        for p in _git(repo, "diff", "--name-only", "HEAD"):
            if p:
                changed.add(p)
        for p in _git(repo, "diff", "--name-only", "--diff-filter=D", "HEAD"):
            if p:
                deleted.add(p)
        # 3) 新增的未跟踪文件（排除 .gitignore 忽略项）
        for p in _git(repo, "ls-files", "--others", "--exclude-standard"):
            if p:
                changed.add(p)
        # 4) 核心运行时模块与 WT_Launcher 引用的 mup_*.py 及其传递本地依赖强制纳入
        for forced_rel in _collect_forced_runtime_files(repo):
            if os.path.isfile(os.path.join(repo, forced_rel)):
                changed.add(forced_rel)
                deleted.discard(forced_rel)

    changed = filter_paths(changed)
    deleted = filter_paths(deleted)
    changed -= deleted
    return changed, deleted


def build_release(
    repo: str,
    full: bool = False,
    sync_ref: str = "wt_last_sync",
    out_dir: Optional[str] = None,
    no_tag: bool = False,
) -> Optional[str]:
    """Build release zip after running caller-callee self-check; returns zip path."""
    target_out_dir = out_dir or os.path.join(repo, "release_out")
    changed, deleted = collect_release_files(repo, full=full, sync_ref=sync_ref)

    if not changed and not deleted:
        print("没有需要打包的文件。")
        return None

    # 发布前必跑「调用方-被调方同包」自检，失败不打包
    launcher_abs = os.path.join(repo, "WT_Launcher.py")
    fallback_launcher_src: Optional[str] = None
    if os.path.isfile(launcher_abs):
        with open(launcher_abs, encoding="utf-8") as fh:
            fallback_launcher_src = fh.read()

    def _read_repo_file(rel: str) -> str:
        with open(os.path.join(repo, rel), encoding="utf-8") as fh:
            return fh.read()

    ok, errors, summary = check_release.check_caller_callee_bundle(
        _read_repo_file,
        changed,
        fallback_launcher_source=fallback_launcher_src,
    )
    check_report = check_release.format_check_report(ok, errors, summary)
    print(check_report)
    if not ok:
        raise RuntimeError("发布前自检未通过，已中止打包。\n" + check_report)

    pkg_prefix = "全量包" if full else "发布包"
    short = subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True
    ).strip()
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    # 构建指纹必须随包走：包内 wt_build_info.py 由本次提交/时间覆写，
    # 现场日志才能回答「这台机器跑的是哪份代码」。只在仓库确有该模块时加入，
    # 避免清单里列出不存在的文件（测试用最小临时仓库没有它）。
    if os.path.isfile(os.path.join(repo, "wt_build_info.py")):
        changed.add("wt_build_info.py")
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    pkg_name = f"{pkg_prefix}_{ts}_{short}"
    pkg_dir = os.path.join(target_out_dir, pkg_name)
    if os.path.exists(pkg_dir):
        shutil.rmtree(pkg_dir)
    os.makedirs(pkg_dir)

    # 复制文件（保持相对目录结构）
    copied = 0
    for rel in sorted(changed):
        src = os.path.join(repo, rel)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(pkg_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        copied += 1

    # 删除清单
    with open(os.path.join(pkg_dir, "deleted.txt"), "w", encoding="utf-8") as f:
        for rel in sorted(deleted):
            f.write(rel + "\n")

    # 覆写包内构建指纹：提交/时间/文件数/同步基准（源码运行时的 git 兜底不打包）
    build_info_path = os.path.join(pkg_dir, "wt_build_info.py")
    if os.path.isfile(build_info_path):
        with open(build_info_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(wt_build_info.render_source(
                short, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                copied, "" if full else sync_ref))

    # 清单.txt（附带「调用方-被调方同包」检查结果）
    with open(os.path.join(pkg_dir, "清单.txt"), "w", encoding="utf-8") as f:
        f.write("WT_Automation " + ("全量快照包" if full else "发布包") + "\n")
        f.write(f"生成时间：{ts}\n")
        f.write(f"源提交：{head}\n")
        if not full:
            f.write(f"同步基准：{sync_ref}\n")
        f.write("=" * 40 + "\n")
        f.write(check_report + "\n")
        f.write("=" * 40 + "\n")
        f.write(f"{'全量' if full else '新增/修改'}文件（{copied} 个）：\n")
        for rel in sorted(changed):
            f.write("  + " + rel + "\n")
        if deleted:
            f.write(f"\n需删除文件（{len(deleted)} 个）：\n")
            for rel in sorted(deleted):
                f.write("  - " + rel + "\n")
        f.write("\n内网机操作：解压后运行  python apply_release.py <内网仓库根目录>\n")

    # 把应用脚本放进包里，方便内网机使用
    apply_src = os.path.join(repo, "apply_release.py")
    if os.path.isfile(apply_src):
        shutil.copy2(apply_src, os.path.join(pkg_dir, "apply_release.py"))

    # 打包
    zip_path = os.path.join(target_out_dir, pkg_name + ".zip")
    if os.path.exists(zip_path):
        os.remove(zip_path)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(pkg_dir):
            for fn in files:
                full_path = os.path.join(root, fn)
                z.write(full_path, os.path.relpath(full_path, pkg_dir))

    # 落盘后二次校验 zip 本身
    zip_ok, zip_errors, zip_summary = check_release.check_zip(zip_path, repo_root=repo)
    if not zip_ok:
        os.remove(zip_path)
        shutil.rmtree(pkg_dir, ignore_errors=True)
        raise RuntimeError(
            "压缩包二次校验失败，已清理。\n"
            + check_release.format_check_report(zip_ok, zip_errors, zip_summary)
        )

    print(f"已生成：{zip_path}")
    print(f"  文件数：{copied}，体积：{os.path.getsize(zip_path) / 1024 / 1024:.1f} MB")

    # 更新同步基准（仅增量模式且未传 --no-tag）
    if not full and not no_tag:
        subprocess.run(["git", "tag", "-f", "wt_last_sync", "HEAD"], cwd=repo, check=True)
        print(f"已更新同步基准 wt_last_sync -> {short}")

    return zip_path


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="生成 WT_Automation 增量或全量发布包")
    parser.add_argument("--full", action="store_true", help="生成全量快照包")
    parser.add_argument("--base", default=None, help="指定增量比较基准（默认 wt_last_sync）")
    parser.add_argument("--out-dir", default=None, help="指定输出目录（默认 release_out/）")
    parser.add_argument(
        "--no-tag",
        action="store_true",
        help="打包后不更新 wt_last_sync 标签",
    )
    args = parser.parse_args(argv)

    repo = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], text=True
    ).strip()
    sync_ref = args.base if args.base else "wt_last_sync"
    try:
        build_release(
            repo=repo,
            full=args.full,
            sync_ref=sync_ref,
            out_dir=args.out_dir,
            no_tag=args.no_tag,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
