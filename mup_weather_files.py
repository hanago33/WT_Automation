# encoding: utf-8
"""项目文件夹里气象数据文件类型的唯一判定口径。

owner：文件夹扫描器（``mup_folder_scan``）与向导的项目文件夹解析器
（``wt_project_workdir_parser``）共用本模块。此前两边各写一套后缀猜测，
TISD 只认 ``-tis``/``tis.`` 之类串匹配，文件名分隔符或年份写法一变就漏检
（例如 ``<塔>-TI-2019.txt``、``<塔> TISD.txt``），后果是综合设置里该塔的
「使用湍流数据」静默保持未勾选。

只按**文件名**分类（目录名不参与），接受 MUP 项目文件夹的命名约定：
    · ``*.tim``            -> tim（内部格式，导入走 --tim）
    · ``*.xml``            -> config-xml（按塔配置）
    · ``*-tim.txt`` 等     -> mast-txt（Windographer 文本，导入走 --mast-txt）
    · ``*-TI.txt``         -> ti
    · ``*-TISD.txt``       -> tisd（``-tis`` 是历史别名，同一类）
标记必须带分隔边界（行首、空白、``-``、``_``、``.``），且后面是分隔符/数字/行尾，
避免 ``statistics.txt`` 这类词尾误命中。同一文件名同时命中 TI 与 TISD 时返回
ambiguous，由调用方决定是否拒绝（扫描器会记歧义；向导不参与该维度）。
"""

import re
from pathlib import PurePosixPath

_SEP = r"[\s_.-]"
TI_MARKER_RE = re.compile(r"(?:^|{sep})ti(?:{sep}|\d|$)".format(sep=_SEP))
# TISD 的规范写法；-tis 是历史别名（旧发现逻辑接受过）。
TISD_MARKER_RE = re.compile(r"(?:^|{sep})tis(?:d|{sep}|\d|$)".format(sep=_SEP))
_TIM_SUFFIX_RE = re.compile(r"(?:^|{sep})tim$".format(sep=_SEP))


def weather_file_kind(name):
    """文件名/相对路径 -> tim|config-xml|mast-txt|ti|tisd|ambiguous|unknown。

    只看 basename；非气象后缀（含其它扩展名）返回 unknown。
    """
    base = PurePosixPath(str(name or "").replace("\\", "/")).name.lower()
    if base.endswith(".tim"):
        return "tim"
    if base.endswith(".xml"):
        return "config-xml"
    if not base.endswith(".txt"):
        return "unknown"
    stem = base[:-4]
    has_tisd = bool(TISD_MARKER_RE.search(stem))
    has_ti = bool(TI_MARKER_RE.search(stem))
    if has_tisd and has_ti:
        return "ambiguous"
    if has_tisd:
        return "tisd"
    if _TIM_SUFFIX_RE.search(stem):
        return "mast-txt"
    if has_ti:
        return "ti"
    return "unknown"


def mast_name_prefix_matches(basename, mast_name):
    """文件名是否以测风塔编号开头，且紧跟的是气象类型标记。

    用于同一文件夹里按 ``<塔>-*`` 命名、但没放进 ``<塔>/`` 子目录的气象文件；
    要求编号后是分隔符、再后面直接是 tim/TI/TISD 标记——避免 ``CS2536`` 把
    ``CS2537-...`` / ``CS2536-2-TI.txt``（另一座塔/子编号）串走。
    """
    base = str(basename or "").lower()
    target = str(mast_name or "").strip().lower()
    if not base or not target or not base.startswith(target):
        return False
    rest = base[len(target):]
    if not rest:
        return True
    if rest[0].isalnum() or rest[0] not in " ._-":
        return False
    token = rest.lstrip(" ._-")
    return token.startswith(("tim", "ti", "tis"))