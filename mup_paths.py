# encoding: utf-8
"""MUP 用户数据根 / vault 根的**唯一解析器**（纯 stdlib、纯只读）。

为什么存在：同一语义此前有三套实现，且互相漂移——
  · `mup_data_files.MUP_DATA_ROOT`：**模块导入时**固化 env，且硬编码 `C:\\ProgramData\\Meteodyn\\MUP`；
  · `mup_assets.MUP_DATA_ROOT`：同一份硬编码的复制（换机即静默空）；
  · `mup_vault_export._mup_base_root()`：自带 env→ini→盘符→默认四级链。
本机真实数据根在 `H:\\ProgramData\\Meteodyn\\MUP`（官方 `PROD_MUPSmartClient.ini` 的 `[data] path`），
C: 不存在 ⇒ 上面两处副本永远返回空、落盘证据静默失效。本模块把三处收敛为单一 owner。

解析优先级（每次调用重新解析，**不缓存**；运行期改 env 立即生效）：
  1. 环境变量 `MUP_DATA_DIR`（只作数据根；base 根或 local_* 目录都接受）
  2. 已安装 MUP 的 `PROD_MUPSmartClient.ini` → `[data] path`（官方真实解析链）
  3. 常见盘符物理存在性探测（H:, C:, D:, E:）
  4. 官方默认 `C:\\ProgramData\\Meteodyn\\MUP`（可能不存在，由调用方降级）

`MUP_VAULT_ROOT` 只影响 ``vault_root()``，不再改写 ``data_root()``：
数据根下还有 user.config / DATA / 粗糙度等资产，切 Vault 根不能把它们一起搬走
（否则 `mup_switch_db` 会在 vault 目录里找 user.config）。
"""
import os
import glob
import configparser

# 数据根环境变量（只此一个）：保持 user.config / 资产目录语义。
ENV_KEYS = ("MUP_DATA_DIR",)
# Vault 根环境变量：显式指定 local_* 或 vault 根，不改变数据根。
VAULT_ENV_KEYS = ("MUP_VAULT_ROOT",)

# 盘符探测顺序：本机真实数据根在 H:（官方 ini 也在 H:）
DEFAULT_DRIVES = ("H:", "C:", "D:", "E:")

# 已安装 MUP 的官方配置文件（[data] path 即用户数据根）
INSTALL_INI_CANDIDATES = (
    r"H:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini",
    r"C:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini",
    r"D:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini",
    r"E:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini",
)

DEFAULT_DATA_ROOT = r"C:\ProgramData\Meteodyn\MUP"


def _env_base():
    """环境变量指定的数据根（存在才返回）。"""
    for key in ENV_KEYS:
        value = os.environ.get(key)
        if value and os.path.isdir(value):
            return value
    return ""


def _ini_base():
    """官方 ini 的 [data] path（默认参数文件，本机只读）。"""
    for ini_path in INSTALL_INI_CANDIDATES:
        if not os.path.isfile(ini_path):
            continue
        try:
            cp = configparser.ConfigParser()
            cp.read(ini_path, encoding="utf-8")
            if cp.has_option("data", "path"):
                expanded = os.path.expandvars(cp.get("data", "path").strip())
                if os.path.isdir(expanded):
                    return expanded
        except Exception:
            continue
    return ""


def _drive_base():
    """按盘符顺序找 `<盘>:\\ProgramData\\Meteodyn\\MUP`。"""
    for drive in DEFAULT_DRIVES:
        candidate = os.path.join(drive, os.sep, "ProgramData", "Meteodyn", "MUP")
        if os.path.isdir(candidate):
            return candidate
    return ""


def data_root():
    """返回 MUP 用户数据根（base 根，其下为 local_<用户>_<GUID>）。

    解析顺序见模块 docstring。第 4 级兜底即使目录不存在也返回默认字符串，
    调用方（locate_data_dir / snapshot）用 isdir 自行降级为空。
    """
    for resolver in (_env_base, _ini_base, _drive_base):
        found = resolver()
        if found:
            return found
    return os.environ.get("MUP_DATA_DIR", DEFAULT_DATA_ROOT)


def local_dirs(base=None):
    """返回 base 下全部 `local_*` **目录**（按修改时间新→旧）。

    名字匹配 `local_*` 的普通文件不是工作区：以前不过滤，调用方会把
    `local_notes.txt` 当成唯一 vault，写盘时才在 mkdir 处炸。目录枚举失败
    （权限/UNC 断开）仍是空列表，由调用方决定如何报告。
    """
    base = base or data_root()
    if not base or not os.path.isdir(base):
        return []
    try:
        candidates = [p for p in glob.glob(os.path.join(base, "local_*"))
                      if os.path.isdir(p)]
        candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    except OSError:
        return []
    return candidates


def newest_local(base=None):
    """返回 base 下最新的 `local_*` 目录；没有则空串。"""
    found = local_dirs(base)
    return found[0] if found else ""


def _has_case_artifacts(root):
    """vault 根下是否已有综合/CFD 产物（.wrp/.wri/.wrm）。

    只决定**默认**选哪个 local_*：新装 MUP 会新建一个空 vault，目录 mtime
    最新但没有任何工程产物；按 mtime 选会把导出/回读引到空目录。
    读取失败视为无产物，不抛。
    """
    synthesis = os.path.join(root, "SYNTHESIS_FILES")
    try:
        with os.scandir(synthesis) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.lower().endswith(
                        (".wrp", ".wri", ".wrm")):
                    return True
    except OSError:
        return False
    return False


def _vault_candidates(base):
    """默认 vault 候选：先有产物的（按 mtime 新→旧），再空目录（新→旧）。"""
    dirs = local_dirs(base)
    with_data = [path for path in dirs if _has_case_artifacts(path)]
    without = [path for path in dirs if path not in with_data]
    return with_data + without


def _env_vault():
    """MUP_VAULT_ROOT 指定的 vault 根（存在才返回；不参与 data_root 解析）。"""
    for key in VAULT_ENV_KEYS:
        value = os.environ.get(key)
        if value and os.path.isdir(value):
            return value
    return ""


def vault_root(explicit=None):
    """返回 vault 根（`local_<用户>_<GUID>`）。

    优先级：显式参数 → MUP_VAULT_ROOT → 数据根下的最新 local_*。
    显式参数与 MUP_VAULT_ROOT 都既接受 vault 根（含 SYNTHESIS_FILES），
    也接受 base 根（自动补最新 local_*）。不可用返回空串（调用方降级为空，不崩）。
    """
    if explicit:
        root = str(explicit).strip()
        if root and os.path.isdir(root):
            if os.path.isdir(os.path.join(root, "SYNTHESIS_FILES")):
                return root
            candidates = _vault_candidates(root)
            return candidates[0] if candidates else root
        return ""
    env_root = _env_vault()
    if env_root:
        if os.path.isdir(os.path.join(env_root, "SYNTHESIS_FILES")):
            return env_root
        candidates = _vault_candidates(env_root)
        return candidates[0] if candidates else env_root
    base = data_root()
    if not base or not os.path.isdir(base):
        return ""
    candidates = _vault_candidates(base)
    if candidates:
        return candidates[0]
    # base 根自身即数据目录（无 local_* 的部署形态）也接受
    return base if os.path.isdir(os.path.join(base, "SYNTHESIS_FILES")) else ""
