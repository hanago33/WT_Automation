# encoding: utf-8
"""构建信息（程序版本指纹）。

为什么需要：发布包/安装包由不同机器上的源码快照拼出来，现场反馈问题时必须
先能回答「这台机器上跑的是哪一份代码」。launcher 启动日志与失败摘要都带这一行，
安装包/发布包生成时由 ``make_release.py`` 把常量覆写成实际提交与时间。

仓库内的默认常量为空：源码目录直接运行时回退为 git 短哈希（带超时，失败即
"开发版"），不会因为不是 git 仓库而影响启动。本模块保持零重依赖，可被
make_release / 安装包脚本安全 import。
"""
from __future__ import annotations

import functools
import os
import subprocess

# 下面三个常量由 make_release.py 在打包时覆写（不在源码仓库里写死值）。
BUILD_COMMIT = ""
BUILD_TIME = ""
BUILD_FILES = 0
BUILD_BASE = ""

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


@functools.lru_cache(maxsize=1)
def _source_commit() -> str:
    """源码目录运行时尽力取 git 短哈希；失败/超时返回空串。"""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_REPO_ROOT, capture_output=True, text=True,
            timeout=2.0, check=False,
        )
        return (out.stdout or "").strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def describe() -> str:
    """一行版本指纹：打包时为「构建 <sha> · <时间> · N 个文件」，源码运行标注开发版。"""
    if BUILD_COMMIT:
        parts = ["构建 {}".format(BUILD_COMMIT)]
        if BUILD_TIME:
            parts.append(str(BUILD_TIME))
        if BUILD_FILES:
            parts.append("{} 个文件".format(BUILD_FILES))
        if BUILD_BASE:
            parts.append("基准 {}".format(BUILD_BASE))
        return " · ".join(parts)
    commit = _source_commit()
    return "开发版（源码目录运行{0}）".format(
        "，git {}".format(commit) if commit else "")


_TEMPLATE = '''# encoding: utf-8
"""构建信息（由 make_release.py 生成，勿手改）。"""
BUILD_COMMIT = {commit!r}
BUILD_TIME = {built_at!r}
BUILD_FILES = {files!r}
BUILD_BASE = {base!r}


def describe() -> str:
    if not BUILD_COMMIT:
        return "开发版（源码目录运行，未打包）"
    parts = ["构建 " + BUILD_COMMIT]
    if BUILD_TIME:
        parts.append(str(BUILD_TIME))
    if BUILD_FILES:
        parts.append("{{}} 个文件".format(BUILD_FILES))
    if BUILD_BASE:
        parts.append("基准 " + BUILD_BASE)
    return " · ".join(parts)


__all__ = ["BUILD_COMMIT", "BUILD_TIME", "BUILD_FILES", "BUILD_BASE",
           "describe"]
'''


def render_source(commit: str, built_at: str, files: int,
                  base: str = "") -> str:
    """生成打包用的 wt_build_info.py 全文（make_release / 安装包脚本共用）。

    生成文件必须自带 ``describe()``：发布包会整文件覆盖仓库里的本模块，
    不能指望「只写常量、逻辑还留在别处」。
    """
    return _TEMPLATE.format(
        commit=str(commit or ""), built_at=str(built_at or ""),
        files=int(files or 0), base=str(base or ""))


__all__ = ["BUILD_COMMIT", "BUILD_TIME", "BUILD_FILES", "BUILD_BASE",
           "describe", "render_source"]