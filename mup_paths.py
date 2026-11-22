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


# --- 生产 vault 根（「副本库不得配对生产 vault」守卫的参照）-------------------
# 显式声明用；内网的生产 vault 在服务器上（如 D:\MUPSQLFTP），客户端本机配置里没有它。
PROD_VAULT_ENV = "MUP_PROD_VAULT_ROOT"

# 「有项目产物」的判据只看这些目录。刻意**不**看 `DATA/`（客户端首次登录自动播种的
# 贴图/模型/土地利用对照表）和 `DATAFILES\WORDTEMPLATE`（.dotx 模板）——那些在全新
# 空 vault 里就有，拿它们判「有内容」会把空沙盒 vault 误认成生产 vault。
PROJECT_CONTENT_DIRS = (
    ("SYNTHESIS_FILES",),
    ("RESULT_FILES",),
    ("FIELD_FILES",),
    ("INFORMATION",),
    ("CALCULATION_POINTS",),
    ("OPTIMIZATION_FILES",),
    ("DATAFILES", "TIMESERIES"),
    ("DATAFILES", "OROGRAPHY"),
    ("DATAFILES", "ROUGHNESS"),
    ("DATAFILES", "MULTIMESO"),
    ("DATAFILES", "LARGEPARK"),
    ("DATAFILES", "AREA"),
)


def has_project_content(root):
    """vault 里是否有项目产物（只看项目目录，不看播种资产）。找到第一个文件即返回。"""
    if not root or not os.path.isdir(root):
        return False
    for parts in PROJECT_CONTENT_DIRS:
        target = os.path.join(str(root), *parts)
        if not os.path.isdir(target):
            continue
        try:
            for _dirpath, _dirnames, filenames in os.walk(target):
                if filenames:
                    return True
        except OSError:
            continue
    return False


def _physical_base():
    """**不受 env 影响**的数据根（ini → 盘符），用于识别生产 vault。

    生产/沙盒判定不能建立在 `MUP_VAULT_ROOT` 上：沙盒场景本来就把它指向沙盒，
    拿它当 base 去扫，扫到的全是沙盒自己的目录，生产 vault 永远认不出来。
    """
    for resolver in (_ini_base, _drive_base):
        found = resolver()
        if found:
            return found
    return ""


def production_vault_root():
    """返回**生产** vault 根（「副本库不得配对生产 vault」守卫的参照）；认不出返回空串。

    与 `vault_root()` 问的是两个不同的问题，不能互换：
      · `vault_root()`：客户端**当前在用**哪个 vault（读写落点）。
      · 本函数：哪个 vault 是**生产**参照（只用于比对，绝不写入）。

    混用会让守卫失效——这正是它存在的理由：
      · 沙盒场景下 `MUP_VAULT_ROOT` 指向沙盒，`vault_root()` 随之指向沙盒；拿它当
        生产参照就是「沙盒比沙盒」，守卫永远不触发。
      · 客户端换库首次登录会**新建**一个空 `local_*`，`newest_local()` 按 mtime 必然
        挑中这个空目录；拿它当生产参照同样是错的（本机实测：空 `820cf17b` 比有数据的
        `be917e43` 新）。

    解析顺序：
      1. `MUP_PROD_VAULT_ROOT`（显式声明；内网生产 vault 在服务器上，必须用它）
      2. 物理 base 根下、当前在用 vault **之外**、**有项目产物**的 `local_*`
         （按 mtime 新→旧取第一个）
      3. 物理 base 根本身（无 `local_*` 的部署形态）且有项目产物

    第 2 条刻意排除「当前在用」的那个：沙盒跑过项目后自己也有产物，不排除就会把
    沙盒当成生产参照，把每一次合法写入都判成「写了生产 vault」。
    认不出（只有一个 local_* 或都没产物）返回空串，由调用方决定放行还是报错——不猜。
    """
    override = os.environ.get(PROD_VAULT_ENV, "").strip()
    if override:
        return override
    base = _physical_base() or data_root()
    if not base or not os.path.isdir(base):
        return ""
    active = _norm(vault_root(None))
    for candidate in local_dirs(base):
        if active and _norm(candidate) == active:
            continue
        if has_project_content(candidate):
            return candidate
    if has_project_content(base) and _norm(base) != active:
        return base
    return ""


def data_vault_root():
    """返回**真实数据所在**的 vault 根（读源用，如按名反查 .tim）；认不出返回空串。

    与守卫用的 `production_vault_root()` 也不同：读源要的是「哪个 vault 里真有文件」，
    所以**当前在用 vault 有内容就用它**（生产机上客户端就指着生产 vault），否则退到
    其他有内容的 `local_*`。`production_vault_root()` 恰恰要排除当前 vault，不能互换。

    解析顺序：`MUP_PROD_VAULT_ROOT` → 当前 vault（有内容）→ 其他有内容的 `local_*`
    → base 根本身（有内容）。
    """
    override = os.environ.get(PROD_VAULT_ENV, "").strip()
    if override:
        return override
    active = vault_root(None)
    if active and has_project_content(active):
        return active
    base = _physical_base() or data_root()
    if not base or not os.path.isdir(base):
        return ""
    for candidate in local_dirs(base):
        if has_project_content(candidate):
            return candidate
    return base if has_project_content(base) else ""


# --- 「副本库不得配对生产 vault」判定（写者与导出通道共用的唯一 owner）---------
# 三个调用方（weather 写者 / terrain 写者 / export 只读通道）此前各自写了一遍
# 「prod_root 有值才比对」，于是 prod_root 解析不出来时**静默放行**——这正是漏洞：
# 客户端指着生产 vault、本机只有这一个有产物的 vault 时，production_vault_root()
# 排除当前 vault 后返回空串，「认不出」被当成了「没有」。
# 这里把三态判定收成一处：能证明不是生产 vault 才放行，证明不了就报 unknown 由调用方拒。
VERDICT_OK = "ok"
VERDICT_IS_PROD = "is_prod"
VERDICT_UNKNOWN = "unknown"


def _anchor(path):
    """把归一后的路径拆成（锚点, 组件元组）；锚点是盘符或 UNC 共享根。"""
    anchor, tail = os.path.splitdrive(path)
    parts = tuple(seg for seg in tail.split(os.sep) if seg and seg != os.curdir)
    return anchor, parts


def is_under(path, base):
    """path 是否在 base 之内（同一锚点；realpath + normcase 归一后按组件比较）。

    不用 `os.path.commonpath`：UNC 共享根 `\\\\server\\share` 在 `ntpath.splitdrive`
    里尾巴是**空串**，commonpath 于是把它当成相对路径并抛
    `ValueError: Can't mix absolute and relative paths`（Python 3.11.9 实测），
    结果是「子路径在共享根内」被判成否。内网沙盒 vault 正是这个形态
    （`\\\\<host>\\MUPSQLFTP_sandbox`），守卫与写盘 journal 都会因此误报越界。
    按组件比较没有这个盲区，也天然挡住 `...\\MUP_evil` 这类纯前缀串。
    """
    if not path or not base:
        return False
    path_anchor, path_parts = _anchor(_norm(path))
    base_anchor, base_parts = _anchor(_norm(base))
    if path_anchor != base_anchor:
        return False
    return path_parts[:len(base_parts)] == base_parts


def copy_vault_verdict(write_root, prod_root=None):
    """判定「副本库的写入/读取点是否就是生产 vault」。返回 (verdict, detail)。

    verdict：
      · `VERDICT_IS_PROD`：能确认 write_root 就是生产 vault ⇒ 调用方必须拒；
      · `VERDICT_UNKNOWN`：write_root 落在客户端数据根内，但认不出生产参照
        （客户端正指着它、或本机没有另一个有产物的 vault）。**无法证明它不是
        生产 vault ⇒ 调用方必须拒**，并提示显式声明 `MUP_PROD_VAULT_ROOT`；
      · `VERDICT_OK`：能证明不是生产 vault（显式参照不同 / 数据根之外 / 有另一个
        有产物的 vault）。

    判定顺序（前一条成立即返回）：
      1. `prod_root` 参数，其次 `MUP_PROD_VAULT_ROOT`——显式声明是唯一确定性依据；
      2. 解析不出物理数据根 ⇒ 无从判断「在根内」，按 OK（`--vault-root` 显式控制仍有效）；
      3. write_root 不在物理数据根内 ⇒ 客户端不可能用它，OK；
      4. 内容启发式（`production_vault_root()`，已排除当前在用 vault）：命中 write_root
         ⇒ IS_PROD；命中别的有产物 vault ⇒ OK——能证明「根内还有一个有产物的 vault
         不是它」，沙盒场景就走这条（沙盒 vault 自己在用、生产 vault 另有内容）；
      5. 其余（根内、没有别的有产物 vault）⇒ UNKNOWN——客户端**当前**指向的那个
         vault 与「唯一有产物的那个」在沙盒/生产两种场景下长得一模一样，证明不了，
         必须显式声明 env。

    刻意不用「按 mtime 取最新 local_*」：换库首次登录会新建空 `local_*`，比生产
    vault 还新，按 mtime 必然挑错。
    """
    if not write_root:
        return VERDICT_UNKNOWN, "缺少写入 vault 根"
    write = _norm(write_root)
    explicit = str(prod_root).strip() if prod_root else os.environ.get(PROD_VAULT_ENV, "").strip()
    if explicit:
        if _norm(explicit) == write:
            return VERDICT_IS_PROD, explicit
        return VERDICT_OK, explicit
    base = _physical_base()
    if not base:
        return VERDICT_OK, ""
    if not is_under(write, base):
        return VERDICT_OK, ""
    guessed = production_vault_root()
    if guessed and _norm(guessed) == write:
        return VERDICT_IS_PROD, guessed
    if guessed:
        return VERDICT_OK, guessed
    return VERDICT_UNKNOWN, base


def _norm(path):
    """比较用路径归一（realpath + normcase）；路径非法时退回字面值，不抛。"""
    try:
        return os.path.normcase(os.path.realpath(str(path)))
    except OSError:
        return os.path.normcase(str(path))
