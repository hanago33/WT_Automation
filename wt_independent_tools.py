# -*- coding: utf-8 -*-
"""WT 独立工具窗：脱离总控台独立运行的录入/导出工具集。

四个页签，全部复用既有模块的公开入口（本文件只编排 UI 与线程，不重复实现业务）：

  1. 综合结果导出 —— 站点检索 → 综合卡列表 → ``mup_offline_export.export_case``；
  2. 气象数据录入 —— 手工填表或从工程目录解析 → ``mup_weather_import.run``；
  3. 地形图录入   —— GeoTIFF → ``mup_terrain_import.run``；
  4. 机型信息录入 —— .wtg → ``mup_turbine_import.run``。

约定：
  * 检索 SQL 的中文/引号字面量一律走 ``mup_weather_import._sql_text``（sqlcmd
    代码页问题的唯一 owner），本文件不自己拼引号；
  * 所有写库操作前二次确认（目标库 / 对象名 / 将写入的数据量），失败必须显式
    弹窗说明，绝不静默；生产库守卫由各 import 模块自己 fail-closed，UI 不提供
    ``--danger-write-prod`` 等价物；
  * 慢操作（sqlcmd 查询、导出、录入）全部后台线程执行，运行期禁用对应按钮，
    状态条提示进度；
  * 纯函数（SQL 生成、行格式化、状态词映射、profile 兜底等）放在模块顶部，
    供 ``tests/test_wt_independent_tools.py`` 无 Tk、无库、无子进程地测试。
"""

from __future__ import annotations

import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
try:
    import wt_msgbox as messagebox
except ImportError:  # 独立运行时（脚本目录不在仓库根）回退原生消息框
    from tkinter import messagebox

try:
    import wt_theme
except Exception:  # noqa: BLE001 —— 主题缺失时退回 ttk.Button，不影响功能
    wt_theme = None

__all__ = [
    "build_site_search_sql",
    "build_case_list_sql",
    "clean_sql_cell",
    "case_status_word",
    "format_site_rows",
    "format_case_rows",
    "query_sites",
    "query_cases",
    "default_export_dir",
    "export_name_preview",
    "export_error_message",
    "profile_to_info",
    "load_connection_info",
    "resolve_export_vault",
    "is_tim_internal",
    "weather_tim_from",
    "parse_float_text",
    "IndependentToolsApp",
    "main",
]


# --------------------------------------------------------------------------
# 纯函数：SQL 生成与行格式化（无 Tk、无库连接，测试直打这里）
# --------------------------------------------------------------------------

_NULL_CELL = "NULL"
_LIKE_ESCAPE = "\\"


def _like_pattern(fragment: str) -> str:
    """把用户输入的站点名片段包成 LIKE 模式，先转义 LIKE 通配符再两端加 %%。

    ``%`` / ``_`` / ``[`` 在 T-SQL LIKE 里是通配符，检索框里按字面量对待
    （现场人员搜「站_甲」不该匹配「站XA甲」），配合 SQL 里的 ``ESCAPE '\\'``。
    """
    text = str(fragment or "").strip()
    if not text:
        raise ValueError("站点名片段为空")
    escaped = (
        text.replace(_LIKE_ESCAPE, _LIKE_ESCAPE + _LIKE_ESCAPE)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
        .replace("[", _LIKE_ESCAPE + "[")
    )
    return "%" + escaped + "%"


def _sql_text_literal(value):
    """中文安全字面量：委托 mup_weather_import._sql_text（唯一 owner），不自己拼引号。"""
    from mup_weather_import import _sql_text

    return _sql_text(value)


def build_site_search_sql(fragment: str) -> str:
    """站点检索 SQL（只读）：名称 LIKE 片段，按最近修改倒序。"""
    literal = _sql_text_literal(_like_pattern(fragment))
    return (
        "SELECT Id, Name FROM dbo.Sites "
        f"WHERE Name LIKE {literal} ESCAPE '\\' "
        "ORDER BY ModificationDate DESC;"
    )


_CASE_SQL_TEMPLATE = (
    "SELECT c.Id AS CaseId, c.Name AS CaseName, w.Id AS WraId, w.SynthesisNumber, "
    "o.ExecutionStatus, o.ErrorCode "
    "FROM dbo.Cases c "
    "JOIN dbo.ComputationObject co ON co.Parent_Id = c.Id "
    "AND co.Discriminator = 'MTDWRAAnalysisObject' "
    "JOIN dbo.WRAAnalysis w ON w.ComputationObject_Id = co.Id "
    "LEFT JOIN dbo.WROutputs o ON o.WRAnalysis_Id = w.Id "
    "WHERE c.Parent_Id = {site_guid} "
    "ORDER BY w.SynthesisNumber;"
)


def build_case_list_sql(site_guid: str) -> str:
    """站点下综合卡列表 SQL（只读）：GUID 字面量同样走 _sql_text。"""
    guid = str(site_guid or "").strip()
    if not guid:
        raise ValueError("站点 GUID 为空")
    return _CASE_SQL_TEMPLATE.format(site_guid=_sql_text_literal(guid))


def clean_sql_cell(value) -> str:
    """清洗 _query_rows 的单元格：sqlcmd 把 NULL 渲染成字面量 ``NULL``，统一归空串。"""
    text = str("" if value is None else value).strip()
    return "" if text.upper() == _NULL_CELL else text


def case_status_word(exec_status, error_code) -> str:
    """综合卡状态词映射：完成 / 已取消 / 原值 / 未知。

    规则（现场口径）：ErrorCode 含 Cancelled = 已取消（最具体，先判）；
    ExecutionStatus=2 且 ErrorCode 空 = 完成；ExecutionStatus 空 = 未知；
    其余把库里的原值直接亮出来。
    """
    status = clean_sql_cell(exec_status)
    err = clean_sql_cell(error_code)
    if err and "cancelled" in err.lower():
        return "已取消"
    if status == "2" and not err:
        return "完成"
    if not status:
        return "未知"
    return status


def format_site_rows(rows) -> list[dict]:
    """站点检索结果 → 展示模型：{guid, name, modified}。短行/缺列一律容错为空。"""
    out: list[dict] = []
    for row in rows or []:
        cells = list(row) + [""] * (3 - len(list(row)))
        out.append({
            "guid": clean_sql_cell(cells[0]),
            "name": clean_sql_cell(cells[1]),
            "modified": clean_sql_cell(cells[2]),
        })
    return out


def format_case_rows(rows) -> list[dict]:
    """综合卡查询结果 → 展示模型：状态词已映射，原值与错误码一并保留。"""
    out: list[dict] = []
    for row in rows or []:
        cells = list(row) + [""] * (6 - len(list(row)))
        out.append({
            "case_id": clean_sql_cell(cells[0]),
            "case_name": clean_sql_cell(cells[1]),
            "wra_id": clean_sql_cell(cells[2]),
            "synthesis": clean_sql_cell(cells[3]),
            "status": case_status_word(cells[4], cells[5]),
            "status_raw": clean_sql_cell(cells[4]),
            "error_code": clean_sql_cell(cells[5]),
        })
    return out


def query_sites(db: str, fragment: str, query_rows=None) -> list[list[str]]:
    """站点检索：db + 片段 → 原始行。``query_rows`` 可注入假实现供测试。"""
    if query_rows is None:
        from mup_weather_import import _query_rows

        query_rows = _query_rows
    return query_rows(str(db or "").strip(), build_site_search_sql(fragment))


def query_cases(db: str, site_guid: str, query_rows=None) -> list[list[str]]:
    """综合卡查询：db + 站点 GUID → 原始行。``query_rows`` 可注入假实现供测试。"""
    if query_rows is None:
        from mup_weather_import import _query_rows

        query_rows = _query_rows
    return query_rows(str(db or "").strip(), build_case_list_sql(site_guid))


# --------------------------------------------------------------------------
# 纯函数：导出路径 / 命名 / 连接配置兜底
# --------------------------------------------------------------------------

_DEFAULT_OUTPUT_SUBDIR = "04-WT输出"


def default_export_dir(base=None) -> Path:
    """导出输出目录默认值：当前目录下的 04-WT输出。"""
    root = Path(base) if base else Path.cwd()
    return root / _DEFAULT_OUTPUT_SUBDIR


def export_name_preview(name: str, synthesis: int) -> dict[str, str]:
    """导出五件套 + manifest 的文件名预览，命名规则归 mup_offline_export 所有。"""
    from mup_offline_export import build_output_names

    return build_output_names(name, int(synthesis))


def export_error_message(exc: Exception) -> str:
    """导出失败的呈现文案：找不到 .wrp 必须点名「Vault 不可达 / 没有产物」，
    不得假装成功；其余失败原因原样透出。"""
    if isinstance(exc, FileNotFoundError):
        return "Vault 不可达或该综合没有产物，请检查连接配置 / 挂载\n\n原因：{}".format(exc)
    try:
        import mup_matrix_expander

        if isinstance(exc, mup_matrix_expander.MatrixExpandError):
            return "Vault 不可达或该综合没有产物，请检查连接配置 / 挂载\n\n原因：{}".format(exc)
    except Exception:  # noqa: BLE001 —— 模块缺失时退回通用文案
        pass
    return "导出失败：{}".format(exc)


_PROFILE_NAME_KEYS = ("name", "profile_name", "config_name")
_PROFILE_DB_KEYS = ("db", "database", "db_name", "localdb_name", "target_db")
_PROFILE_VAULT_KEYS = ("vault_root", "vault", "vault_uri", "data_root")
_PROFILE_LOGIN_KEYS = ("login", "login_name", "user", "username", "mup_login", "account")


def _flat_text(value) -> str:
    """只接受标量；dict/list 一律当“没有”，避免把整个配置块 str() 到界面上。"""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return str(value).strip()


def profile_to_info(prof) -> dict[str, str]:
    """连接配置对象/字典 → 状态条信息。绝不读取 password / 连接串字段。

    兼容两种形状：
      · ``mup_profiles`` 的嵌套结构 ``{name, db:{database...}, vault:{root,uri},
        mup:{login}}``（首选）；
      · 旧的扁平结构 ``{name, db, vault_root, login}``（对象属性也算）。
    """
    if isinstance(prof, dict):
        source = prof
    elif prof is None:
        source = {}
    else:
        source = {key: getattr(prof, key, None) for key in (
            "name", "profile_name", "config_name", "db", "database", "db_name",
            "localdb_name", "target_db", "vault_root", "vault_uri", "vault",
            "data_root", "login", "login_name", "user", "username", "mup_login",
            "account")}
    db_section = source.get("db") if isinstance(source.get("db"), dict) else {}
    vault_section = source.get("vault") if isinstance(source.get("vault"), dict) else {}
    mup_section = source.get("mup") if isinstance(source.get("mup"), dict) else {}

    def pick_section(section, keys):
        for key in keys:
            text = _flat_text(section.get(key))
            if text:
                return text
        return ""

    def pick_flat(keys):
        for key in keys:
            text = _flat_text(source.get(key))
            if text:
                return text
        return ""

    return {
        "name": (pick_flat(_PROFILE_NAME_KEYS) or "(未配置)"),
        "db": (pick_section(db_section, ("database", "db_name"))
               or pick_flat(_PROFILE_DB_KEYS)),
        "vault_root": (pick_section(vault_section, ("root",))
                       or pick_flat(_PROFILE_VAULT_KEYS)),
        "vault_uri": (pick_section(vault_section, ("uri",))
                      or pick_flat(("vault_uri",))),
        "login": (pick_section(mup_section, ("login",))
                  or pick_flat(_PROFILE_LOGIN_KEYS)),
    }


def load_connection_info(env=None) -> dict[str, str]:
    """连接配置三段兜底：mup_profiles.active_profile() → 环境变量 → 全空。

    ``mup_profiles`` 是可选模块：导入失败或返回空时用
    ``MUP_LOCALDB_NAME`` / ``MUP_VAULT_ROOT`` 兜底，配置名显示「(未配置)」。
    """
    env = os.environ if env is None else env
    try:
        import mup_profiles
    except Exception:  # noqa: BLE001 —— 可选模块，缺了就走兜底
        mup_profiles = None
    if mup_profiles is not None:
        try:
            prof = mup_profiles.active_profile()
        except Exception:  # noqa: BLE001 —— 配置模块坏了也不崩，走兜底
            prof = None
        if prof is not None:
            return profile_to_info(prof)
    return {
        "name": "(未配置)",
        "db": str(env.get("MUP_LOCALDB_NAME", "") or ""),
        "vault_root": str(env.get("MUP_VAULT_ROOT", "") or ""),
        "vault_uri": str(env.get("MUP_VAULT_URI", "")
                         or env.get("MUP_SEND_VAULT_URI", "") or ""),
        "login": "",
    }


def resolve_export_vault(configured="") -> str:
    """导出用 vault 根：配置给了本地/UNC 根则优先，否则问 mup_vault_export。

    配置给的是数据根（其下有 `local_*`）时交给 `mup_paths.vault_root` 归一，
    避免把 base 根直接当 vault、在 `SYNTHESIS_FILES` 下找不到 `.wrp`。
    解析不出返回空串（导出侧会得到明确的「Vault 不可达」报错，不假装成功）。
    """
    configured = str(configured or "").strip()
    if configured:
        try:
            import mup_paths
            resolved = mup_paths.vault_root(configured)
            if resolved:
                return resolved
        except Exception:  # noqa: BLE001 —— 归一失败就用原值，由导出侧报错
            pass
        return configured
    try:
        import mup_vault_export
    except Exception:  # noqa: BLE001
        return ""
    try:
        return mup_vault_export.resolve_vault_root() or ""
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------
# 纯函数：录入输入辅助
# --------------------------------------------------------------------------

_TIM_MAGIC = b"VERSION2.0"


def is_tim_internal(path) -> bool:
    """.tim 是否为内部格式（头 32 字节含 VERSION2.0，口径与 WT_Launcher 一致）。"""
    try:
        with open(path, "rb") as fh:
            return _TIM_MAGIC in fh.read(32)
    except OSError:
        return False


def weather_tim_from(mast_name, tim_path):
    """气象录入的 tim 来源选择：显式给了内部 .tim 就用文件（返回 None）；
    否则按塔名从来源库反查（返回塔名），与 WT_Launcher 数据层录入同口径。"""
    if tim_path and is_tim_internal(tim_path):
        return None
    name = str(mast_name or "").strip()
    return name or None


def parse_float_text(text):
    """UI 数值输入解析：合法返回 float，非法/空返回 None（调用方给明确报错）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------


class IndependentToolsApp:
    """独立工具窗主窗口：顶部状态条 + 四个页签。"""

    def __init__(self, root: tk.Tk):
        self.root = root
        self._conn_info: dict[str, str] = {}
        self._site_rows: list[dict] = []
        self._case_rows: list[dict] = []
        self._current_site: dict | None = None
        self._parsed_masts: list[dict] = []
        self._build_ui()
        self.refresh_connection()

    # ---- 通用组件 ----

    def _button(self, parent, text, command, tone="secondary"):
        """优先 wt_theme.create_flat_button，主题不可用退回 ttk.Button。"""
        if wt_theme is not None and hasattr(wt_theme, "create_flat_button"):
            try:
                return wt_theme.create_flat_button(
                    parent, text=text, command=command, tone=tone)
            except Exception:  # noqa: BLE001
                pass
        return ttk.Button(parent, text=text, command=command)

    def _field_row(self, parent, label, initial="", width=14, browse=None):
        """一行「标签 + 输入框（+ 可选浏览按钮）」，返回 StringVar。"""
        var = tk.StringVar(value=initial)
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=2)
        ttk.Label(frame, text=label, width=width, anchor="e").pack(side="left", padx=(0, 6))
        ttk.Entry(frame, textvariable=var).pack(side="left", fill="x", expand=True)
        if browse is not None:
            self._button(frame, "浏览…", lambda: self._pick_file(var, browse)).pack(
                side="left", padx=(6, 0))
        return var

    def _pick_file(self, var, filetypes):
        chosen = filedialog.askopenfilename(parent=self.root, filetypes=filetypes)
        if chosen:
            var.set(chosen)

    def _tree(self, parent, columns, widths, height=8, on_select=None):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=height)
        for col, width in zip(columns, widths):
            tree.heading(col, text=col)
            tree.column(col, width=width, anchor="w")
        bar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        tree.pack(side="left", fill="both", expand=True)
        bar.pack(side="left", fill="y")
        frame.pack(fill="both", expand=True)
        if on_select is not None:
            tree.bind("<<TreeviewSelect>>", on_select)
        return tree

    def _run_bg(self, work, on_done):
        """work() 在后台线程执行，结果/异常统一回到 UI 线程 on_done(ok, payload)。"""
        def worker():
            try:
                payload = work()
            except Exception as exc:  # noqa: BLE001 —— 后台异常必须回到 UI 呈现，绝不静默
                self.root.after(0, lambda: on_done(False, exc))
            else:
                self.root.after(0, lambda: on_done(True, payload))

        threading.Thread(target=worker, daemon=True).start()

    def _set_status(self, text):
        self.status_var.set(text)

    def _require_db(self, db: str, title: str) -> str:
        db = str(db or "").strip()
        if not db:
            messagebox.showerror(
                title, "目标数据库为空：请先在「刷新配置」里确认连接配置，或手工填写目标库。",
                parent=self.root)
        return db

    def _confirm_write(self, title, db, object_name, amount, extra=""):
        """所有写库操作前的二次确认：目标库 / 对象名 / 将写入的数据量。"""
        message = "请确认写入：\n\n  目标库：{}\n  对象名：{}\n  将写入：{}".format(
            db, object_name, amount)
        if extra:
            message += "\n" + extra
        message += "\n\n确定继续？"
        return bool(messagebox.askyesno(title, message, parent=self.root))

    def _show_import_result(self, title, res):
        """ImportResult 统一出口：成功/失败都弹窗说明，绝不静默。"""
        detail = str(getattr(res, "message", "") or "")
        verify = getattr(res, "data", {}).get("verify") or {}
        if verify.get("counts"):
            detail += "\n校验计数：{}".format(verify["counts"])
        for issue in getattr(res, "issues", []) or []:
            detail += "\n问题：{} {}".format(issue.code, issue.message)
        if getattr(res, "ok", False):
            messagebox.showinfo(title, "完成。\n\n{}".format(detail), parent=self.root)
            self._set_status("{} 完成".format(title))
        else:
            messagebox.showerror(title, "失败。\n\n{}".format(detail), parent=self.root)
            self._set_status("{} 失败".format(title))

    # ---- 布局 ----

    def _build_ui(self):
        self.root.title("WT 独立工具窗（气象 / 地形 / 机型 / 综合结果导出）")
        self.root.geometry("880x660")

        self._build_statusbar()
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=4)
        self._build_export_tab()
        self._build_weather_tab()
        self._build_terrain_tab()
        self._build_turbine_tab()

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(self.root, textvariable=self.status_var, relief="sunken",
                  anchor="w").pack(fill="x", side="bottom")

    def _build_statusbar(self):
        bar = ttk.LabelFrame(self.root, text="连接状态")
        bar.pack(fill="x", padx=8, pady=(8, 2))
        self.var_profile_name = tk.StringVar(value="—")
        self.var_profile_db = tk.StringVar(value="—")
        self.var_profile_vault = tk.StringVar(value="—")
        self.var_profile_login = tk.StringVar(value="—")
        for row, (label, var) in enumerate((
                ("配置名", self.var_profile_name),
                ("目标数据库", self.var_profile_db),
                ("Vault 根", self.var_profile_vault),
                ("MUP 登录", self.var_profile_login))):
            ttk.Label(bar, text=label, width=10, anchor="e").grid(
                row=row, column=0, sticky="e", padx=(4, 2), pady=1)
            ttk.Label(bar, textvariable=var, anchor="w").grid(
                row=row, column=1, sticky="w", pady=1)
        self._button(bar, "刷新配置", self.refresh_connection).grid(
            row=0, column=2, rowspan=4, padx=12)

    def refresh_connection(self):
        self._conn_info = load_connection_info()
        self.var_profile_name.set(self._conn_info.get("name", "") or "(未配置)")
        self.var_profile_db.set(self._conn_info.get("db", "") or "(空)")
        vault_display = self._conn_info.get("vault_root", "")
        if not vault_display:
            uri = self._conn_info.get("vault_uri", "")
            vault_display = "FTP " + uri if uri else "(空)"
        self.var_profile_vault.set(vault_display)
        self.var_profile_login.set(self._conn_info.get("login", "") or "(空)")
        # 录入页目标库默认跟随连接配置（已有手工值不覆盖）
        db = self._conn_info.get("db", "")
        for var in (getattr(self, "var_weather_db", None),
                    getattr(self, "var_terrain_db", None),
                    getattr(self, "var_turbine_db", None)):
            if var is not None and not var.get().strip() and db:
                var.set(db)
        vault = self._conn_info.get("vault_root", "")
        for var in (getattr(self, "var_weather_vault", None),
                    getattr(self, "var_terrain_vault", None)):
            if var is not None and not var.get().strip() and vault:
                var.set(vault)
        # 服务器库形态（只有 FTP vault URI、没有本地 vault 根）默认勾选
        # 「服务器结果」；本地库形态默认不勾选，仍走原来的本地路径导出。
        # 用户手工改过勾选后，刷新配置不再覆盖（下次自动值变化时才重新应用）。
        server_mode = (not vault) and bool(self._conn_info.get("vault_uri", ""))
        var = getattr(self, "var_server_mode", None)
        if var is not None:
            prev_auto = getattr(self, "_server_mode_auto", None)
            if prev_auto is None or bool(var.get()) == bool(prev_auto):
                var.set(server_mode)
            self._server_mode_auto = server_mode
        self._set_status("连接配置已刷新")

    # ---- 页签 1：综合结果导出 ----

    def _build_export_tab(self):
        frame = ttk.Frame(self.notebook)
        self.notebook.add(frame, text="综合结果导出")

        search = ttk.Frame(frame)
        search.pack(fill="x", pady=(6, 2))
        self.var_site_query = tk.StringVar()
        ttk.Label(search, text="站点名片段：").pack(side="left")
        ttk.Entry(search, textvariable=self.var_site_query, width=28).pack(
            side="left", padx=6)
        self.btn_search = self._button(search, "检索", self.search_sites, tone="primary")
        self.btn_search.pack(side="left")

        site_box = ttk.LabelFrame(frame, text="站点（选中后查询综合卡）")
        site_box.pack(fill="both", expand=True, pady=2)
        self.tree_sites = self._tree(
            site_box, ("站点名", "SiteGUID", "最近修改"), (220, 280, 140),
            height=6, on_select=self._on_site_selected)

        case_box = ttk.LabelFrame(frame, text="综合卡")
        case_box.pack(fill="both", expand=True, pady=2)
        self.tree_cases = self._tree(
            case_box, ("综合号", "状态", "Case 名", "CaseGUID"), (70, 70, 220, 280),
            height=6)

        mode = ttk.Frame(frame)
        mode.pack(fill="x", pady=(0, 2))
        self.var_server_mode = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            mode, text="服务器结果（FTP vault → 本地后解析）",
            variable=self.var_server_mode).pack(side="left")
        self.var_server_overwrite = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            mode, text="覆盖已有文件",
            variable=self.var_server_overwrite).pack(side="left", padx=(10, 0))
        ttk.Label(
            mode, foreground="#8a5a00",
            text="勾选后走 MupSendHost fetch：先 Save 到本地，再离线导出五件套"
        ).pack(side="left", padx=(8, 0))

        out = ttk.Frame(frame)
        out.pack(fill="x", pady=(2, 6))
        self.var_export_dir = tk.StringVar(value=str(default_export_dir()))
        ttk.Label(out, text="输出目录：").pack(side="left")
        ttk.Entry(out, textvariable=self.var_export_dir).pack(
            side="left", fill="x", expand=True, padx=6)
        self._button(out, "浏览…", self._pick_export_dir).pack(side="left")
        self.btn_export = self._button(out, "导出", self.export_selected, tone="success")
        self.btn_export.pack(side="left", padx=(6, 0))

    def _pick_export_dir(self):
        chosen = filedialog.askdirectory(parent=self.root)
        if chosen:
            self.var_export_dir.set(chosen)

    def search_sites(self):
        fragment = self.var_site_query.get().strip()
        if not fragment:
            messagebox.showinfo("站点检索", "请先输入站点名片段。", parent=self.root)
            return
        db = self._require_db(self._conn_info.get("db", ""), "站点检索")
        if not db:
            return
        self.btn_search.config(state="disabled")
        self._set_status("检索站点中…")

        def work():
            return format_site_rows(query_sites(db, fragment))

        def done(ok, payload):
            self.btn_search.config(state="normal")
            if not ok:
                self._set_status("站点检索失败")
                messagebox.showerror(
                    "站点检索", "检索失败：{}".format(payload), parent=self.root)
                return
            self._site_rows = payload
            self._fill_tree(self.tree_sites, payload,
                            lambda r: (r["name"], r["guid"], r["modified"]))
            self._case_rows = []
            self._fill_tree(self.tree_cases, [], lambda r: ())
            self._set_status("检索到 {} 个站点".format(len(payload)))

        self._run_bg(work, done)

    def _on_site_selected(self, _event=None):
        sel = self.tree_sites.selection()
        if not sel:
            return
        site = self._site_rows[int(sel[0])]
        self._current_site = site
        db = self._require_db(self._conn_info.get("db", ""), "综合卡查询")
        if not db:
            return
        self._set_status("查询综合卡中…")

        def work():
            return format_case_rows(query_cases(db, site["guid"]))

        def done(ok, payload):
            if not ok:
                self._set_status("综合卡查询失败")
                messagebox.showerror(
                    "综合卡查询", "查询失败：{}".format(payload), parent=self.root)
                return
            self._case_rows = payload
            self._fill_tree(
                self.tree_cases, payload,
                lambda r: (r["synthesis"], r["status"], r["case_name"], r["case_id"]))
            self._set_status("站点「{}」共 {} 张综合卡".format(
                site["name"], len(payload)))

        self._run_bg(work, done)

    def _fill_tree(self, tree, rows, render):
        tree.delete(*tree.get_children())
        for idx, row in enumerate(rows):
            tree.insert("", "end", iid=str(idx), values=render(row))

    def export_selected(self):
        sel = self.tree_cases.selection()
        if not sel:
            messagebox.showinfo("综合结果导出", "请先在综合卡列表里选中一行。", parent=self.root)
            return
        site = self._current_site or {}
        row = self._case_rows[int(sel[0])]
        try:
            synthesis = int(row["synthesis"])
        except (TypeError, ValueError):
            messagebox.showerror(
                "综合结果导出", "综合号不是整数：{}".format(row["synthesis"] or "(空)"),
                parent=self.root)
            return
        case_guid = row["case_id"]
        if not case_guid:
            messagebox.showerror("综合结果导出", "该行 CaseGUID 为空，无法导出。", parent=self.root)
            return
        out_dir = self.var_export_dir.get().strip() or str(default_export_dir())
        site_name = site.get("name", "")

        # 服务器库形态：文件字节在 FTP vault，必须先 Save 到本地再解析。
        # 走 MupSendHost 的 fetch 模式（只读，不建对象、不登录 HPC）。
        if self.var_server_mode.get():
            self._export_from_server(row, site_name, synthesis, out_dir)
            return

        vault = resolve_export_vault(self._conn_info.get("vault_root", ""))
        preview = ""
        try:
            names = export_name_preview(site_name, synthesis)
            preview = "\n  ".join(
                names[key] for key in ("frequency", "turbulence", "production",
                                       "synthesis", "iec", "manifest"))
        except Exception:  # noqa: BLE001 —— 预览失败不挡导出
            preview = "(命名规则解析失败)"
        if not messagebox.askyesno(
                "综合结果导出",
                "将导出综合结果（只读 vault，写本地目录）：\n\n"
                "  站点：{}\n  综合：S{}\n  输出目录：{}\n  Vault：{}\n\n"
                "将写出：\n  {}\n\n继续？".format(
                    site_name or "(未知)", synthesis, out_dir,
                    vault or "(自动解析)", preview),
                parent=self.root):
            return
        self.btn_export.config(state="disabled")
        self._set_status("导出中…")

        def work():
            from mup_offline_export import export_case

            return export_case(
                out_dir, case=case_guid, synthesis=synthesis,
                name=site.get("name", ""), vault=vault or None)

        def done(ok, payload):
            self.btn_export.config(state="normal")
            if not ok:
                self._set_status("导出失败")
                messagebox.showerror(
                    "综合结果导出", export_error_message(payload), parent=self.root)
                return
            names = [Path(p).name for p in payload.files.values()]
            self._set_status("导出完成：{} → {}".format(len(names), payload.output_dir))
            messagebox.showinfo(
                "综合结果导出",
                "导出完成，共 {} 个文件：\n\n  {}\n\nmanifest：{}".format(
                    len(names), "\n  ".join(names), payload.manifest_path),
                parent=self.root)

        self._run_bg(work, done)

    def _export_from_server(self, row, site_name, synthesis, out_dir):
        """服务器库导出：vault Save 到本地 → 离线导出五件套（只读链）。"""
        wra_id = str(row.get("wra_id", "") or "").strip()
        if not wra_id:
            messagebox.showerror(
                "综合结果导出",
                "该综合卡没有 WRAAnalysis.Id，无法定位服务器结果文件。\n"
                "请先在「综合卡」里重新检索（查询会带出 WraId）。",
                parent=self.root)
            return
        db = self._require_db(self._conn_info.get("db", ""), "服务器结果导出")
        if not db:
            return
        vault_uri = (self._conn_info.get("vault_uri", "")
                     or os.environ.get("MUP_SEND_VAULT_URI", "")
                     or os.environ.get("MUP_VAULT_URI", "")).strip()
        if not vault_uri:
            messagebox.showerror(
                "综合结果导出",
                "连接配置没有 vault_uri，环境里也没有 MUP_SEND_VAULT_URI / "
                "MUP_VAULT_URI。\n服务器库的结果文件必须先通过 vault 拉到本地。",
                parent=self.root)
            return
        try:
            from mup_send_host import redact_text
            vault_display = redact_text(vault_uri)
        except Exception:  # noqa: BLE001 —— 仅展示用
            vault_display = vault_uri

        overwrite = bool(getattr(self, "var_server_overwrite", None)
                         and self.var_server_overwrite.get())
        preview = ""
        try:
            names = export_name_preview(site_name, synthesis)
            preview = "\n  ".join(
                names[key] for key in ("frequency", "turbulence", "production",
                                       "synthesis", "iec", "manifest"))
        except Exception:  # noqa: BLE001 —— 预览失败不挡导出
            preview = "(命名规则解析失败)"
        if not messagebox.askyesno(
                "综合结果导出",
                "将从服务器库 + FTP vault 下载结果，再在本地解析：\n\n"
                "  目标库：{}\n  站点：{}\n  综合：S{}\n  WRA：{}\n"
                "  Vault：{}\n  输出目录：{}\n\n"
                "将写出：\n  {}\n\n"
                "只读（SELECT + vault 下载），不执行写库 SQL；"
                "框架 Save 的副作用未观测。\n"
                "覆盖已有文件：{}。继续？".format(
                    db, site_name or "(未知)", synthesis, wra_id,
                    vault_display, out_dir, preview,
                    "是" if overwrite else "否（同名文件会失败）"),
                parent=self.root):
            return

        self.btn_export.config(state="disabled")
        self._set_status("服务器下载中…")

        def work():
            import mup_result_fetch

            return mup_result_fetch.fetch_results(
                wra_id, db=db, out_dir=out_dir, wrp_only=True, parse=True,
                name=site_name, vault_uri=vault_uri, overwrite=overwrite,
                env_extra={"MUP_SEND_VAULT_URI": vault_uri})

        def done(ok, payload):
            self.btn_export.config(state="normal")
            if not ok:
                self._set_status("服务器导出失败")
                messagebox.showerror(
                    "综合结果导出", export_error_message(payload), parent=self.root)
                return
            if not payload.get("ok"):
                self._set_status("服务器导出失败：{}".format(payload.get("reason")))
                warnings = "\n".join(
                    "  " + str(item) for item in (payload.get("warnings") or []))
                # 逐文件/逐解析项错误单独列出，避免只剩一个 reason。
                details = []
                for item in (payload.get("files") or []):
                    if item.get("status") != "ok":
                        details.append("  - {}（{}）：{}".format(
                            item.get("displayName") or "(无文件名)",
                            item.get("fileId") or "?",
                            item.get("error") or "失败"))
                for item in ((payload.get("parse") or {}).get("items") or []):
                    if not item.get("ok"):
                        details.append("  - 解析 {}：{}".format(
                            Path(str(item.get("source") or "")).name or "?",
                            item.get("error") or "失败"))
                messagebox.showerror(
                    "综合结果导出",
                    "服务器结果导出失败（{}）。\n\n文件：{}\n{}{}{}".format(
                        payload.get("reason"),
                        len(payload.get("files") or []),
                        "\n".join(details),
                        "\n\n" if details and warnings else "",
                        warnings),
                    parent=self.root)
                return
            parsed = (payload.get("parse") or {}).get("items") or []
            files = payload.get("files") or []
            self._set_status("服务器导出完成：{} 个下载 / {} 份解析".format(
                len(files), len(parsed)))
            messagebox.showinfo(
                "综合结果导出",
                "服务器结果下载并解析完成。\n\n"
                "  下载：{} 个文件 → {}\n  解析：{} 份 → {}".format(
                    len(files), payload.get("outDir"),
                    len(parsed), payload.get("parseOutDir") or payload.get("outDir")),
                parent=self.root)

        self._run_bg(work, done)

    # ---- 页签 2：气象数据录入 ----

    def _build_weather_tab(self):
        frame = ttk.Frame(self.notebook)
        self.notebook.add(frame, text="气象数据录入")
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True, padx=6, pady=6)

        self.var_mast_name = self._field_row(body, "测风塔名")
        self.var_mast_lon = self._field_row(body, "经度")
        self.var_mast_lat = self._field_row(body, "纬度")
        self.var_mast_elev = self._field_row(body, "海拔")
        self.var_mast_height = self._field_row(body, "高度（米）")
        self.var_mast_tim = self._field_row(
            body, "tim 文件（可空）",
            browse=[("内部 .tim", "*.tim"), ("所有文件", "*.*")])
        self.var_mast_ti = self._field_row(
            body, "TI 文件（可空）", browse=[("TI 文件", "*.txt"), ("所有文件", "*.*")])
        self.var_mast_tisd = self._field_row(
            body, "TISD 文件（可空）", browse=[("TISD 文件", "*.txt"), ("所有文件", "*.*")])

        parsed = ttk.Frame(body)
        parsed.pack(fill="x", pady=(6, 2))
        ttk.Label(parsed, text="工程解析：", width=14, anchor="e").pack(side="left")
        self.cmb_masts = ttk.Combobox(parsed, state="disabled", width=36)
        self.cmb_masts.pack(side="left", padx=6)
        self.cmb_masts.bind("<<ComboboxSelected>>", self._on_parsed_mast_selected)
        self._button(parsed, "从项目文件夹解析", self.parse_project_folder).pack(side="left")

        self.var_weather_db = self._field_row(body, "目标库")
        self.var_weather_vault = self._field_row(body, "副本 vault 根")
        action = ttk.Frame(body)
        action.pack(fill="x", pady=(8, 0))
        self.btn_weather = self._button(action, "录入气象对象", self.run_weather_import,
                                        tone="success")
        self.btn_weather.pack(side="right")

    def parse_project_folder(self):
        work_dir = filedialog.askdirectory(
            title="选择工程目录（含 03-测风塔数据）", parent=self.root)
        if not work_dir:
            return
        try:
            import wt_project_workdir_parser

            entries = wt_project_workdir_parser.parse_all_masts(work_dir)
        except Exception as exc:  # noqa: BLE001 —— 解析失败只提示，不崩
            messagebox.showerror("从项目文件夹解析", "解析失败：{}".format(exc), parent=self.root)
            return
        if not entries:
            messagebox.showinfo(
                "从项目文件夹解析", "该目录下未解析到测风塔（03-测风塔数据）。", parent=self.root)
            return
        self._parsed_masts = entries
        names = [
            str(((e or {}).get("runtime_config") or {}).get("mastName") or "(未命名)")
            for e in entries
        ]
        self.cmb_masts.config(values=names, state="readonly")
        self.cmb_masts.current(0)
        self._apply_parsed_mast(0)
        self._set_status("解析到 {} 座测风塔，已填入第一座".format(len(entries)))

    def _on_parsed_mast_selected(self, _event=None):
        self._apply_parsed_mast(max(self.cmb_masts.current(), 0))

    def _apply_parsed_mast(self, index):
        if not (0 <= index < len(self._parsed_masts)):
            return
        ent = self._parsed_masts[index]
        rc = (ent or {}).get("runtime_config") or {}
        self.var_mast_name.set(str(rc.get("mastName") or ""))
        for var, key in ((self.var_mast_lat, "latitude"),
                         (self.var_mast_lon, "longitude"),
                         (self.var_mast_elev, "elevation"),
                         (self.var_mast_height, "hubHeight")):
            var.set(str(rc.get(key) or ""))
        self.var_mast_tim.set(str(rc.get("mastImportFilePath") or ""))
        self.var_mast_ti.set(str(rc.get("tiFilePath") or ""))
        self.var_mast_tisd.set(str(rc.get("tisFilePath") or ""))

    def run_weather_import(self):
        import mup_weather_import

        name = self.var_mast_name.get().strip()
        lat = parse_float_text(self.var_mast_lat.get())
        lon = parse_float_text(self.var_mast_lon.get())
        elev = parse_float_text(self.var_mast_elev.get())
        height = parse_float_text(self.var_mast_height.get())
        missing = []
        if not name:
            missing.append("测风塔名")
        for label, value in (("纬度", lat), ("经度", lon),
                             ("海拔", elev), ("高度（米）", height)):
            if value is None:
                missing.append(label)
        if missing:
            messagebox.showerror(
                "气象数据录入", "以下字段缺失或不是数值：{}".format("、".join(missing)),
                parent=self.root)
            return
        tim = self.var_mast_tim.get().strip()
        ti = self.var_mast_ti.get().strip()
        tisd = self.var_mast_tisd.get().strip()
        files = mup_weather_import.SourceFiles(
            tim=Path(tim) if tim else None,
            ti=Path(ti) if ti else None,
            tisd=Path(tisd) if tisd else None)
        spec = mup_weather_import.MastSpec(
            name=name, latitude=lat, longitude=lon, elevation=elev, height=height,
            access_level=mup_weather_import.ACCESS_LEVELS["private"])
        issues = spec.validate() + files.validate()
        if issues:
            messagebox.showerror(
                "气象数据录入",
                "输入不合法：\n" + "\n".join(i.message for i in issues), parent=self.root)
            return
        db = self._require_db(self.var_weather_db.get(), "气象数据录入")
        if not db:
            return
        vault = self.var_weather_vault.get().strip()
        tim_from = weather_tim_from(name, tim)
        source_files = sum(1 for p in (tim, ti, tisd) if p)
        out_dir = default_export_dir() / "weather_import" / name
        if not self._confirm_write(
                "气象数据录入", db, name,
                "气象对象 1 个（来源文件 {} 个：tim/TI/TISD）".format(source_files),
                extra="  副本 vault：{}".format(vault or "(未指定，按模块默认解析)")):
            return
        self.btn_weather.config(state="disabled")
        self._set_status("气象录入中…")

        def work():
            return mup_weather_import.run(
                spec, files, db, apply=True,
                out_dir=Path(out_dir),
                vault_root=Path(vault) if vault else None,
                tim_from=tim_from, source_db=self._weather_source_db())

        def done(ok, payload):
            self.btn_weather.config(state="normal")
            if not ok:
                self._set_status("气象录入失败")
                messagebox.showerror(
                    "气象数据录入", "录入异常：{}".format(payload), parent=self.root)
                return
            self._show_import_result("气象数据录入", payload)

        self._run_bg(work, done)

    def _weather_source_db(self):
        """tim_from 反查的来源库：MUP_SOURCE_DB 显式指定优先，缺省走 mup_sql 默认。"""
        env = (os.environ.get("MUP_SOURCE_DB") or "").strip()
        if env:
            return env
        try:
            import mup_sql

            return mup_sql.default_db_name()
        except Exception:  # noqa: BLE001
            return "MUPLocalDb"

    # ---- 页签 3：地形图录入 ----

    def _build_terrain_tab(self):
        frame = ttk.Frame(self.notebook)
        self.notebook.add(frame, text="地形图录入")
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True, padx=6, pady=6)

        self.var_terrain_tif = self._field_row(
            body, "GeoTIFF 文件", browse=[("GeoTIFF", "*.tif *.tiff"), ("所有文件", "*.*")])
        self.var_terrain_name = self._field_row(body, "地形名称")
        self.var_terrain_db = self._field_row(body, "目标库")
        self.var_terrain_vault = self._field_row(body, "副本 vault 根")
        action = ttk.Frame(body)
        action.pack(fill="x", pady=(8, 0))
        self.btn_terrain = self._button(action, "录入地形", self.run_terrain_import,
                                        tone="success")
        self.btn_terrain.pack(side="right")

    def run_terrain_import(self):
        import mup_terrain_import

        tif = self.var_terrain_tif.get().strip()
        name = self.var_terrain_name.get().strip()
        if not tif or not Path(tif).is_file():
            messagebox.showerror("地形图录入", "请先选择有效的 GeoTIFF 文件。", parent=self.root)
            return
        if not name:
            name = Path(tif).stem
            self.var_terrain_name.set(name)
        spec = mup_terrain_import.TerrainSpec(
            terrain_name=name,
            access_level=2)  # Private（GUI 建型默认，MTDAccessLevel.Private=2）
        issues = spec.validate()
        if issues:
            messagebox.showerror(
                "地形图录入",
                "输入不合法：\n" + "\n".join(i.message for i in issues), parent=self.root)
            return
        db = self._require_db(self.var_terrain_db.get(), "地形图录入")
        if not db:
            return
        vault = self.var_terrain_vault.get().strip()
        out_dir = default_export_dir() / "terrain_import" / name
        if not self._confirm_write(
                "地形图录入", db, name, "GeoTIFF 1 幅（原样复制进副本 vault）",
                extra="  文件：{}\n  副本 vault：{}".format(
                    tif, vault or "(未指定，按模块默认解析)")):
            return
        self.btn_terrain.config(state="disabled")
        self._set_status("地形录入中…")

        def work():
            return mup_terrain_import.run(
                spec, Path(tif), db, apply=True,
                out_dir=Path(out_dir),
                vault_root=Path(vault) if vault else None)

        def done(ok, payload):
            self.btn_terrain.config(state="normal")
            if not ok:
                self._set_status("地形录入失败")
                messagebox.showerror(
                    "地形图录入", "录入异常：{}".format(payload), parent=self.root)
                return
            self._show_import_result("地形图录入", payload)

        self._run_bg(work, done)

    # ---- 页签 4：机型信息录入 ----

    def _build_turbine_tab(self):
        frame = ttk.Frame(self.notebook)
        self.notebook.add(frame, text="机型信息录入")
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True, padx=6, pady=6)

        self.var_turbine_wtg = self._field_row(
            body, ".wtg 文件", browse=[("Windographer 风机文件", "*.wtg"),
                                       ("所有文件", "*.*")])
        self.var_turbine_name = self._field_row(body, "WTType.Name")
        self.var_turbine_model = self._field_row(body, "TurbineModel")
        self.var_turbine_version = self._field_row(body, "曲线版本名")
        self.var_turbine_db = self._field_row(body, "目标库")
        action = ttk.Frame(body)
        action.pack(fill="x", pady=(8, 0))
        self.btn_turbine = self._button(action, "录入机型", self.run_turbine_import,
                                        tone="success")
        self.btn_turbine.pack(side="right")

    def run_turbine_import(self):
        import mup_turbine_import

        wtg = self.var_turbine_wtg.get().strip()
        name = self.var_turbine_name.get().strip()
        model = self.var_turbine_model.get().strip()
        version = self.var_turbine_version.get().strip()
        if not wtg or not Path(wtg).is_file():
            messagebox.showerror("机型信息录入", "请先选择有效的 .wtg 文件。", parent=self.root)
            return
        parsed = mup_turbine_import.parse_wtg(wtg)
        if not parsed.ok:
            messagebox.showerror(
                "机型信息录入", "解析 .wtg 失败：{}".format(parsed.message), parent=self.root)
            return
        points = len(parsed.data.get("points") or [])
        spec = mup_turbine_import.TurbineSpec(
            name=name, version_name=version, turbine_model=model,
            access_level=2)  # Private（GUI 建型默认，MTDAccessLevel.Private=2）
        issues = spec.validate()
        if issues:
            messagebox.showerror(
                "机型信息录入",
                "输入不合法：\n" + "\n".join(i.message for i in issues), parent=self.root)
            return
        db = self._require_db(self.var_turbine_db.get(), "机型信息录入")
        if not db:
            return
        out_dir = default_export_dir() / "turbine_import" / name
        if not self._confirm_write(
                "机型信息录入", db, name,
                "机型 1 个（曲线版本 {}，点位 {} 个：功率+推力）".format(version, points)):
            return
        self.btn_turbine.config(state="disabled")
        self._set_status("机型录入中…")

        def work():
            return mup_turbine_import.run(spec, Path(wtg), db, apply=True,
                                          out_dir=Path(out_dir))

        def done(ok, payload):
            self.btn_turbine.config(state="normal")
            if not ok:
                self._set_status("机型录入失败")
                messagebox.showerror(
                    "机型信息录入", "录入异常：{}".format(payload), parent=self.root)
                return
            self._show_import_result("机型信息录入", payload)

        self._run_bg(work, done)


def main():
    """独立启动入口：``python wt_independent_tools.py``。"""
    try:
        import wt_dpi

        wt_dpi.enable_process_dpi_awareness()
    except Exception:  # noqa: BLE001 —— DPI 设置失败不影响功能
        pass
    root = tk.Tk()
    IndependentToolsApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
