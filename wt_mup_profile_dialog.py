# encoding: utf-8
"""「连接配置」对话框：把 MUP 自带命名连接做成可查看、可修改、可切换的配置中心。

设计要点
--------
1. **默认来自 MUP**：`mup_profiles` 读 MUP 的 `user.config` 命名配置（数据库/
   Vault/HPC/登录名），本对话框只做展示与覆盖，不复制一套平行事实。
2. **可改可切**：MUP 配置写「覆盖层」，自定义配置写全量；切换只改 WT 自己的
   store，不写 MUP 的配置文件（MUP 永远保持用户原样）。
3. **口令永不过界面回显**：口令只允许写入本地文件，界面只显示文件路径。
   这里不导入 `mup_profiles` 的私有解析；也不读取 Password 节点。
4. **运行中不许换库**：`can_apply` 回调由启动器提供（队列/子进程运行时返回
   False），避免半途把写库目标换掉。
5. 纯函数（表单值 ↔ patch、摘要、测试结果格式化）与 Tk 类分离，测试不建窗口。

本模块只被 GUI 调用；导入失败（例如无 Tk 的环境）不影响 CLI/宿主链。
"""
from __future__ import annotations

import os
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, simpledialog, ttk
try:
    import wt_msgbox as messagebox
except ImportError:  # 独立运行时（脚本目录不在仓库根）回退原生消息框
    from tkinter import messagebox
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    import wt_theme
except Exception:  # noqa: BLE001
    wt_theme = None

try:
    import mup_profiles as mp
except Exception:  # noqa: BLE001
    mp = None

__all__ = [
    "profile_summary",
    "pick_initial_name",
    "form_values",
    "build_patch",
    "merge_profile_patch",
    "format_test_result",
    "default_secret_path",
    "MupProfileDialog",
    "open_dialog",
]

_CHECK_LABELS = {
    "db": "数据库",
    "vault": "Vault",
    "mup": "MUP 安装",
    "hpc": "HPC",
}

_VAULT_LABELS = {
    "local": "本机目录",
    "shared": "共享目录 (UNC)",
    "ftp": "FTP",
}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是")


def profile_summary(profile: dict[str, Any] | None) -> str:
    """一行摘要：数据库 / Vault / HPC。不含任何口令字段。"""
    if not isinstance(profile, dict):
        return ""
    db = profile.get("db") if isinstance(profile.get("db"), dict) else {}
    vault = profile.get("vault") if isinstance(profile.get("vault"), dict) else {}
    hpc = profile.get("hpc") if isinstance(profile.get("hpc"), dict) else {}

    server = str(db.get("server") or "").strip() or "(默认服务器)"
    database = str(db.get("database") or "").strip() or "(未设置库名)"
    bits = ["库：{} / {}".format(server, database)]

    kind = str(vault.get("kind") or "").strip().lower()
    if kind == "ftp":
        target = str(vault.get("uri") or "").strip() or "(未设置 FTP)"
    elif kind in ("local", "shared"):
        target = str(vault.get("root") or "").strip() or "(自动解析本机 Vault)"
    else:
        target = "(未设置)"
    if kind:
        bits.append("Vault：{} {}".format(_VAULT_LABELS.get(kind, kind), target))
    else:
        bits.append("Vault：{}".format(target))

    if hpc.get("isLocal"):
        bits.append("HPC：本机")
    else:
        bits.append("HPC：{}".format(str(hpc.get("url") or "").strip() or "(未设置)"))
    return "；".join(bits)


def pick_initial_name(profiles: list[dict[str, Any]], active_name: str = "") -> str:
    """列表初始选中：已保存的活动配置 → 第一个受支持的 → 第一条。"""
    if not profiles:
        return ""
    active_name = str(active_name or "").strip()
    if active_name:
        for profile in profiles:
            if profile.get("name") == active_name:
                return active_name
    for profile in profiles:
        if profile.get("db", {}).get("supported", True):
            return str(profile.get("name") or "")
    return str(profiles[0].get("name") or "")


def form_values(profile: dict[str, Any] | None) -> dict[str, Any]:
    """生效配置 → 表单值。只有路径字段，没有口令值。"""
    profile = profile if isinstance(profile, dict) else {}
    db = profile.get("db") if isinstance(profile.get("db"), dict) else {}
    vault = profile.get("vault") if isinstance(profile.get("vault"), dict) else {}
    hpc = profile.get("hpc") if isinstance(profile.get("hpc"), dict) else {}
    mup = profile.get("mup") if isinstance(profile.get("mup"), dict) else {}
    prod_names = db.get("prodDbNames")
    if isinstance(prod_names, (list, tuple)):
        prod_text = ";".join(str(x) for x in prod_names if str(x).strip())
    else:
        prod_text = str(prod_names or "").strip()
    return {
        "db_server": str(db.get("server") or ""),
        "db_database": str(db.get("database") or ""),
        "db_connection_mode": str(db.get("connectionMode") or ""),
        "db_login": str(db.get("login") or ""),
        "db_password_file": str(db.get("sqlPasswordFile") or ""),
        "db_backend": str(db.get("backend") or "dotnet"),
        "db_sqlcmd": str(db.get("sqlcmd") or ""),
        "db_prod_dbs": prod_text,
        "db_connection_string_file": str(db.get("connectionStringFile") or ""),
        "vault_kind": str(vault.get("kind") or ""),
        "vault_root": str(vault.get("root") or ""),
        "vault_uri": str(vault.get("uri") or ""),
        "vault_password_file": str(vault.get("passwordFile") or ""),
        "hpc_url": str(hpc.get("url") or ""),
        "hpc_login": str(hpc.get("login") or ""),
        "hpc_password_file": str(hpc.get("passwordFile") or ""),
        "hpc_template": str(hpc.get("template") or ""),
        "hpc_version": str(hpc.get("version") or ""),
        "hpc_api_mode": str(hpc.get("apiMode") or ""),
        "hpc_insecure_tls": bool(hpc.get("insecureTls")),
        "mup_install_dir": str(mup.get("installDir") or ""),
        "mup_settings": str(mup.get("settings") or ""),
        "mup_login": str(mup.get("login") or ""),
    }


def _clean_path(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return os.path.expandvars(os.path.expanduser(text))


def _split_names(value: Any) -> list[str]:
    text = str(value or "").replace("，", ";").replace(",", ";")
    names = []
    for part in text.split(";"):
        part = part.strip()
        if part and part not in names:
            names.append(part)
    return names


def build_patch(values: dict[str, Any], base_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """表单值 → `save_profile` 可接受的 patch。

    校验在返回前完成，失败抛 ``ValueError``（UI 捕获后提示），不会写半套。
    生产库名单为空是危险的（等于关闭生产守卫），因此这里 fail-closed。
    """
    db = (base_profile or {}).get("db") if isinstance((base_profile or {}).get("db"), dict) else {}
    mode = str(values.get("db_connection_mode") or db.get("connectionMode") or "").strip()
    if not mode:
        # 无既有值：填了登录名就按用户名口令，否则沿用 Windows。
        mode = "UserPassword" if str(values.get("db_login") or "").strip() else "Windows"

    database = str(values.get("db_database") or "").strip()
    if not database:
        raise ValueError("数据库名不能为空。")
    server = str(values.get("db_server") or "").strip()
    if not server:
        raise ValueError("数据库服务器不能为空（LocalDB 可填 (localdb)\\Meteodyn）。")

    prod_names = _split_names(values.get("db_prod_dbs"))
    if not prod_names:
        raise ValueError("生产库名单不能为空：它是写入保护的最后一道闸，空名单等于放行所有库。")

    backend = str(values.get("db_backend") or "dotnet").strip().lower()
    if backend not in ("dotnet", "sqlcmd"):
        raise ValueError("SQL 通道只能是 dotnet 或 sqlcmd。")

    user_password = mode.lower() in ("userpassword", "user/password", "sql")
    login = str(values.get("db_login") or "").strip() if user_password else ""
    password_file = _clean_path(values.get("db_password_file")) if user_password else ""
    if user_password and not login:
        raise ValueError("认证方式是用户名口令时必须填登录名。")
    if user_password and not password_file:
        raise ValueError("认证方式是用户名口令时必须指定口令文件（口令不写进配置）。")

    vault_kind = str(values.get("vault_kind") or "").strip().lower()
    if vault_kind and vault_kind not in _VAULT_LABELS:
        raise ValueError("Vault 类型只能是 local / shared / ftp。")
    vault_root = _clean_path(values.get("vault_root"))
    vault_uri = str(values.get("vault_uri") or "").strip()
    if vault_kind == "ftp" and not vault_uri:
        raise ValueError("Vault 类型为 FTP 时必须填 FTP 地址。")
    vault_password_file = _clean_path(values.get("vault_password_file"))
    if vault_kind == "ftp" and vault_uri:
        # 带登录名的 FTP 必须配口令文件：此前对话框只收 DB/HPC 口令，FTP 写通道
        # 拿空口令去连，写者直接认证失败（2026-11-25 内网地形步实测）。
        try:
            ftp_user = urlsplit(vault_uri).username or ""
        except ValueError:
            ftp_user = ""
        if ftp_user and not vault_password_file:
            raise ValueError(
                "FTP 地址带登录名时必须指定口令文件（口令不写进配置）。")
    if vault_kind == "shared" and not vault_root:
        raise ValueError("Vault 类型为共享目录时必须填 UNC 路径。")

    hpc_url = str(values.get("hpc_url") or "").strip()
    hpc_login = str(values.get("hpc_login") or "").strip()
    hpc_password_file = _clean_path(values.get("hpc_password_file"))
    if hpc_url and bool(hpc_login) != bool(hpc_password_file):
        raise ValueError("HPC 登录名与口令文件必须同时填写或同时留空。")

    return {
        "db": {
            "server": server,
            "database": database,
            "connectionMode": mode,
            "login": login,
            "sqlPasswordFile": password_file,
            "backend": backend,
            "sqlcmd": _clean_path(values.get("db_sqlcmd")),
            "prodDbNames": prod_names,
            "connectionStringFile": _clean_path(values.get("db_connection_string_file")),
        },
        "vault": {
            "kind": vault_kind,
            "root": vault_root,
            "uri": vault_uri,
            "passwordFile": vault_password_file,
        },
        "hpc": {
            "url": hpc_url,
            "login": hpc_login,
            "passwordFile": hpc_password_file,
            "template": str(values.get("hpc_template") or "").strip(),
            "version": str(values.get("hpc_version") or "").strip(),
            "apiMode": str(values.get("hpc_api_mode") or "").strip(),
            "insecureTls": _as_bool(values.get("hpc_insecure_tls")),
        },
        "mup": {
            "installDir": _clean_path(values.get("mup_install_dir")),
            "settings": _clean_path(values.get("mup_settings")),
            "login": str(values.get("mup_login") or "").strip(),
        },
    }


def merge_profile_patch(profile: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """浅合并（每个 section 一层）：供「未保存先测试」使用。"""
    merged = dict(profile or {})
    for section in ("db", "vault", "hpc", "mup"):
        base = merged.get(section) if isinstance(merged.get(section), dict) else {}
        extra = patch.get(section) if isinstance(patch.get(section), dict) else {}
        merged[section] = dict(base, **extra)
    return merged


def format_test_result(result: dict[str, Any] | None) -> str:
    """`test_connection` 结果 → 多行中文结论（不含口令）。"""
    if not isinstance(result, dict):
        return "连接测试没有返回结果。"
    ok = bool(result.get("ok"))
    lines = ["✓ 连接测试通过" if ok else "✗ 连接测试未通过"]
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        name = str(check.get("name") or "")
        label = _CHECK_LABELS.get(name, name or "检查")
        mark = "✓" if check.get("ok") else "✗"
        detail = str(check.get("detail") or "").strip()
        lines.append("{} {}：{}".format(mark, label, detail or ("正常" if check.get("ok") else "失败")))
    warning = str(result.get("warning") or "").strip()
    if warning:
        lines.append("⚠ " + warning)
    return "\n".join(lines)


def default_secret_path(kind: str, profile_name: str) -> str:
    """口令文件默认位置：%LOCALAPPDATA%\\WT_Automation\\secrets\\<kind>_<slug>.txt。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    slug = re.sub(r"[^0-9A-Za-z_-]+", "_", str(profile_name or "").strip()).strip("_")
    slug = slug or "profile"
    kind = re.sub(r"[^0-9A-Za-z_-]+", "_", str(kind or "secret")).strip("_") or "secret"
    return str(Path(base) / "WT_Automation" / "secrets" / "{}_{}.txt".format(kind, slug))


# 口令字段 → 默认文件名前缀（与使用说明 §1.4 的 {sql|hpc|ftp} 一致）。
# DB 字段名以 db_ 开头但通道是 SQL；Vault 口令实际就是 FTP 口令。
_SECRET_KIND = {
    "db_password_file": "sql",
    "vault_password_file": "ftp",
    "hpc_password_file": "hpc",
}


def secret_kind_for(field_key: str) -> str:
    """把表单口令字段映射成默认口令文件前缀（未知字段退回首段）。"""
    if field_key in _SECRET_KIND:
        return _SECRET_KIND[field_key]
    return str(field_key or "").split("_")[0] or "secret"


class MupProfileDialog(tk.Toplevel):
    """连接配置窗口。

    parent     : 父窗口
    can_apply  : () -> bool；返回 False 时拒绝切换（业务运行中）
    on_applied : (profile: dict) -> None；切换成功后回调（刷新启动器标签）
    """

    def __init__(self, parent, *, on_applied: Callable[[dict], None] | None = None,
                 can_apply: Callable[[], bool] | None = None, theme: dict | None = None,
                 extra_tabs: list[tuple[str, Callable[[tk.Frame], None]]] | None = None,
                 initial_tab: int = 0):
        if mp is None:
            raise RuntimeError("mup_profiles 模块不可用，无法打开连接配置。")
        super().__init__(parent)
        self.parent = parent
        self.on_applied = on_applied
        self.can_apply = can_apply or (lambda: True)
        self.theme = theme or (getattr(wt_theme, "THEME", None) or {})
        self.extra_tabs = list(extra_tabs or [])
        self.initial_tab = int(initial_tab or 0)
        self.title("MUP 连接配置")
        self.transient(parent)
        self.resizable(True, True)
        try:
            self.grab_set()
        except Exception:  # noqa: BLE001
            pass

        self.current_profile: dict[str, Any] | None = None
        self.profiles: list[dict[str, Any]] = []
        self._test_running = False
        self._test_result: dict[str, Any] | None = None
        self._test_error = ""
        self.mup_login_combo: ttk.Combobox | None = None
        self.vars: dict[str, tk.Variable] = {}
        self._build_ui()
        self.refresh_profiles()

        self.update_idletasks()
        # 默认尺寸必须容纳表单实际宽度（125% DPI 下 reqwidth≈1280；旧上限 1180
        # 会把右侧输入框切掉）。上限取屏幕可用区域，小屏再退化为 980/680。
        width = max(980, min(self.winfo_reqwidth(),
                             max(980, self.winfo_screenwidth() - 80)))
        height = max(680, min(self.winfo_reqheight(),
                              max(680, self.winfo_screenheight() - 120)))
        self.geometry("{}x{}".format(width, height))

    # ── 构建 ──────────────────────────────────────────────────────────
    def _build_ui(self):
        pad = {"padx": 6, "pady": 3}
        outer = tk.Frame(self)
        outer.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.profile_page = tk.Frame(self.notebook)
        self.notebook.add(self.profile_page, text="  🔌 连接配置  ")
        outer = self.profile_page

        header = tk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 8))
        tk.Label(header, text="当前生效：", font=("Microsoft YaHei UI", 10, "bold")).pack(side=tk.LEFT)
        self.active_var = tk.StringVar(value="")
        tk.Label(header, textvariable=self.active_var, fg="#1e40af",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side=tk.LEFT, padx=(4, 8))
        tk.Button(header, text="刷新配置", command=self.refresh_profiles).pack(side=tk.RIGHT)
        tk.Label(header, text="口令只写本地文件，界面/日志不显示口令。",
                 fg="#64748b", font=("Microsoft YaHei UI", 9)).pack(side=tk.RIGHT, padx=(0, 12))

        body = tk.Frame(outer)
        body.pack(fill=tk.BOTH, expand=True)

        left = tk.Frame(body, width=250)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left.pack_propagate(False)
        tk.Label(left, text="MUP 命名配置", anchor="w",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(fill=tk.X)
        box = tk.Frame(left)
        box.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.listbox = tk.Listbox(box, exportselection=False, activestyle="none",
                                  font=("Microsoft YaHei UI", 10))
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        tk.Label(left, text="MUP = 来自 MUP 客户端；自定义 = 仅在 WT 中。",
                 fg="#64748b", wraplength=230, justify=tk.LEFT,
                 font=("Microsoft YaHei UI", 8)).pack(fill=tk.X, pady=(4, 0))

        right = tk.Frame(body)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.name_var = tk.StringVar(value="")
        self.source_var = tk.StringVar(value="")
        self.summary_var = tk.StringVar(value="")
        head = tk.Frame(right)
        head.pack(fill=tk.X)
        tk.Label(head, textvariable=self.name_var, font=("Microsoft YaHei UI", 12, "bold"),
                 anchor="w").pack(side=tk.LEFT)
        tk.Label(head, textvariable=self.source_var, fg="#64748b",
                 font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT, padx=(8, 0))
        tk.Label(right, textvariable=self.summary_var, anchor="w", justify=tk.LEFT,
                 fg="#0f172a", wraplength=700,
                 font=("Microsoft YaHei UI", 9)).pack(fill=tk.X, pady=(2, 8))

        db_box = tk.LabelFrame(right, text=" 数据库 ", padx=8, pady=6)
        db_box.pack(fill=tk.X, pady=(0, 6))
        self._entry(db_box, "服务器", "db_server", row=0, width=40)
        self._entry(db_box, "数据库名", "db_database", row=0, col=2, width=28)
        self._entry(db_box, "认证方式", "db_connection_mode", row=1, width=16, state="readonly")
        self._entry(db_box, "登录名", "db_login", row=1, col=2, width=28)
        self._entry(db_box, "口令文件", "db_password_file", row=2, width=40)
        tk.Button(db_box, text="浏览…", command=lambda: self._browse_file("db_password_file")).grid(
            row=2, column=2, sticky="w")
        tk.Button(db_box, text="写入口令…", command=lambda: self._prompt_password("db_password_file")).grid(
            row=2, column=3, sticky="w", padx=(4, 0))
        self._entry(db_box, "SQL 通道", "db_backend", row=3, width=16)
        self._entry(db_box, "sqlcmd 路径（可选）", "db_sqlcmd", row=3, col=2, width=28)
        self._entry(db_box, "生产库名单（分号分隔）", "db_prod_dbs", row=4, width=40)
        self._entry(db_box, "连接串文件（可选）", "db_connection_string_file", row=4, col=2, width=28)
        tk.Label(db_box, text="生产库名单内的库，数据层写入一律拒绝（只读查看/导出不受影响）。",
                 fg="#b45309", font=("Microsoft YaHei UI", 8)).grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(4, 0))

        vault_box = tk.LabelFrame(right, text=" Vault（工程产物根） ", padx=8, pady=6)
        vault_box.pack(fill=tk.X, pady=(0, 6))
        self._entry(vault_box, "类型", "vault_kind", row=0, width=16)
        self._entry(vault_box, "根目录（local/shared）", "vault_root", row=0, col=2, width=40)
        self._entry(vault_box, "FTP 地址（ftp）", "vault_uri", row=1, width=40)
        self._entry(vault_box, "FTP 口令文件", "vault_password_file", row=2, width=40)
        tk.Button(vault_box, text="浏览…",
                  command=lambda: self._browse_file("vault_password_file")).grid(
            row=2, column=2, sticky="w")
        tk.Button(vault_box, text="写入口令…",
                  command=lambda: self._prompt_password("vault_password_file")).grid(
            row=2, column=3, sticky="w", padx=(4, 0))

        hpc_box = tk.LabelFrame(right, text=" 集群 HPC ", padx=8, pady=6)
        hpc_box.pack(fill=tk.X, pady=(0, 6))
        self._entry(hpc_box, "地址", "hpc_url", row=0, width=36)
        self._entry(hpc_box, "登录名", "hpc_login", row=0, col=2, width=22)
        self._entry(hpc_box, "口令文件", "hpc_password_file", row=1, width=36)
        tk.Button(hpc_box, text="写入口令…", command=lambda: self._prompt_password("hpc_password_file")).grid(
            row=1, column=2, sticky="w")
        self._entry(hpc_box, "作业模板", "hpc_template", row=2, width=20)
        self._entry(hpc_box, "版本", "hpc_version", row=2, col=2, width=16)
        self._entry(hpc_box, "API 模式", "hpc_api_mode", row=2, col=4, width=14)
        self.vars["hpc_insecure_tls"] = tk.BooleanVar(value=False)
        tk.Checkbutton(hpc_box, text="跳过 TLS 校验（仅内网自签证书）",
                       variable=self.vars["hpc_insecure_tls"]).grid(
            row=3, column=0, columnspan=3, sticky="w")

        mup_box = tk.LabelFrame(right, text=" MUP 客户端 ", padx=8, pady=6)
        mup_box.pack(fill=tk.X)
        self._entry(mup_box, "安装目录", "mup_install_dir", row=0, width=46)
        self._entry(mup_box, "设置文件", "mup_settings", row=1, width=46)
        self._entry(mup_box, "登录名", "mup_login", row=0, col=2, width=20)
        tk.Label(
            mup_box,
            text="MUP 登录名决定**新写入对象**的 OwnerId（已有对象归属不变）；"
                 "必须是库内 dbo.Identities 里已有的 MUPUserObject，否则写者会"
                 "fail-closed。下拉为这台机器记录/保存过的账号，也可以直接输入新账号。",
            anchor="w", justify="left", fg="#64748b",
            font=("Microsoft YaHei UI", 8), wraplength=620,
        ).grid(row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

        actions = tk.Frame(outer)
        actions.pack(fill=tk.X, pady=(10, 0))
        self.btn_apply = tk.Button(actions, text="应用并关闭", command=self.apply_current,
                                   bg="#059669", fg="white", relief=tk.FLAT,
                                   font=("Microsoft YaHei UI", 10, "bold"), padx=18, pady=5)
        self.btn_apply.pack(side=tk.LEFT)
        tk.Button(actions, text="保存修改", command=self.save_current).pack(side=tk.LEFT, padx=(8, 0))
        self.btn_test = tk.Button(actions, text="测试连接", command=self.test_current)
        self.btn_test.pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(actions, text="另存为副本…", command=self.clone_current).pack(side=tk.LEFT, padx=(8, 0))
        self.btn_reset = tk.Button(actions, text="恢复默认", command=self.reset_current)
        self.btn_reset.pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(actions, text="关闭", command=self.destroy).pack(side=tk.RIGHT)

        self.status_var = tk.StringVar(value="")
        tk.Label(outer, textvariable=self.status_var, anchor="w", justify=tk.LEFT,
                 fg="#334155", wraplength=1100,
                 font=("Microsoft YaHei UI", 9)).pack(fill=tk.X, pady=(6, 0))

        for title, builder in self.extra_tabs:
            page_bg = (self.theme or {}).get("bg", "#f8fafc")
            page = tk.Frame(self.notebook, bg=page_bg)
            self.notebook.add(page, text="  {}  ".format(title))
            try:
                builder(page)
            except Exception as exc:  # noqa: BLE001 —— 单个页签失败不影响连接配置
                tk.Label(
                    page, text="加载失败：{}".format(exc), bg=page_bg,
                    fg="#dc2626", justify=tk.LEFT, wraplength=900,
                    font=("Microsoft YaHei UI", 9),
                ).pack(fill=tk.X, padx=16, pady=16)
        try:
            last = max(0, self.notebook.index("end") - 1)
            self.notebook.select(min(max(0, self.initial_tab), last))
        except Exception:  # noqa: BLE001
            pass

    def _entry(self, parent, label: str, key: str, row: int, col: int = 0, width: int = 24,
               state: str = "normal"):
        tk.Label(parent, text=label + "：", anchor="e").grid(row=row, column=col, sticky="e", padx=(0, 4), pady=2)
        var = tk.StringVar(value="")
        self.vars[key] = var
        if key == "mup_login" and mp is not None:
            # 账号记忆：可下拉选择之前用过/保存过的 MUP 登录名，也可直接输入。
            # 账号是 OwnerId 的解析值，不是口令，落 mup_profiles.json 无敏感风险。
            try:
                values = mp.known_mup_logins()
            except Exception:  # noqa: BLE001
                values = []
            entry = ttk.Combobox(parent, textvariable=var, values=values,
                                 width=max(8, int(width) - 2))
            self.mup_login_combo = entry
        else:
            entry = tk.Entry(parent, textvariable=var, width=width, state=state)
        if state == "readonly":
            entry.configure(disabledforeground="#0f172a")
        entry.grid(row=row, column=col + 1, sticky="w", padx=(0, 12), pady=2)
        return entry

    # ── 列表与加载 ────────────────────────────────────────────────────
    def refresh_profiles(self, select: str | None = None):
        try:
            self.profiles = mp.effective_profiles()
            active = mp.active_profile()
            self.active_var.set("{}（{}）".format(active.get("name", ""),
                                                 active.get("db", {}).get("database", "")))
        except Exception as exc:  # noqa: BLE001
            self.profiles = []
            self.active_var.set("(读取失败)")
            self.status_var.set("读取连接配置失败：{}".format(exc))
            return
        self.listbox.delete(0, tk.END)
        for profile in self.profiles:
            suffix = " [MUP]" if profile.get("source") == "mup" else " [自定义]"
            if not profile.get("db", {}).get("supported", True):
                suffix += " ⚠ 不支持"
            self.listbox.insert(tk.END, str(profile.get("name") or "") + suffix)
        target = select or pick_initial_name(self.profiles, str(active.get("name") or ""))
        self.select_profile(target)

    def select_profile(self, name: str):
        for idx, profile in enumerate(self.profiles):
            if profile.get("name") == name:
                self.listbox.selection_clear(0, tk.END)
                self.listbox.selection_set(idx)
                self.listbox.see(idx)
                self._load_profile(profile)
                return
        if self.profiles:
            self.listbox.selection_set(0)
            self._load_profile(self.profiles[0])

    def _on_select(self, _event=None):
        selection = self.listbox.curselection()
        if not selection:
            return
        idx = int(selection[0])
        if 0 <= idx < len(self.profiles):
            self._load_profile(self.profiles[idx])

    def _load_profile(self, profile: dict[str, Any]):
        self.current_profile = profile
        values = form_values(profile)
        for key, var in self.vars.items():
            if isinstance(var, tk.BooleanVar):
                var.set(bool(values.get(key)))
            else:
                var.set("" if values.get(key) is None else str(values.get(key)))
        self.name_var.set(str(profile.get("name") or ""))
        source = "来自 MUP 客户端" if profile.get("source") == "mup" else "仅保存在 WT"
        if not profile.get("db", {}).get("supported", True):
            source += " · 当前 SQL 通道不支持此访问方式"
        self.source_var.set(source)
        self.summary_var.set(profile_summary(profile))
        is_custom = profile.get("source") == "custom"
        try:
            self.btn_reset.configure(text="删除此配置" if is_custom else "恢复默认")
        except Exception:  # noqa: BLE001
            pass
        self.status_var.set("")

    # ── 表单操作 ──────────────────────────────────────────────────────
    def _values(self) -> dict[str, Any]:
        out = {}
        for key, var in self.vars.items():
            try:
                out[key] = var.get()
            except Exception:  # noqa: BLE001
                out[key] = ""
        return out

    def _patch_from_form(self) -> dict[str, Any]:
        return build_patch(self._values(), self.current_profile)

    def _browse_file(self, key: str):
        current = str(self.vars[key].get() or "").strip()
        initial = os.path.dirname(current) if current else os.path.dirname(
            default_secret_path(secret_kind_for(key), self.name_var.get()))
        path = filedialog.askopenfilename(parent=self, title="选择口令文件",
                                          initialdir=initial)
        if path:
            self.vars[key].set(path)

    def _prompt_password(self, key: str):
        """口令只在内存里传给写文件函数，不落日志、不写配置。"""
        suggested = str(self.vars[key].get() or "").strip() or default_secret_path(
            secret_kind_for(key), self.name_var.get())
        target = filedialog.asksaveasfilename(
            parent=self, title="口令保存到文件", initialfile=os.path.basename(suggested),
            initialdir=os.path.dirname(suggested) or None,
            defaultextension=".txt")
        if not target:
            return
        password = simpledialog.askstring("写入口令", "口令（不会显示、不会写进配置）：",
                                          show="*", parent=self)
        if not password:
            return
        overwrite = False
        if os.path.exists(target):
            overwrite = messagebox.askyesno("覆盖确认", "口令文件已存在，是否覆盖？", parent=self)
            if not overwrite:
                return
        try:
            mp.write_password_file(target, password, overwrite=overwrite)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("写入失败", str(exc), parent=self)
            return
        self.vars[key].set(target)
        self.status_var.set("口令已写入文件：{}".format(target))

    def save_current(self) -> bool:
        if not self.current_profile:
            return False
        try:
            patch = self._patch_from_form()
            mp.save_profile(self.current_profile["name"], patch)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("保存失败", str(exc), parent=self)
            return False
        name = self.current_profile["name"]
        login = str(self.vars.get("mup_login").get() if self.vars.get("mup_login")
                    else "").strip()
        if login:
            try:
                values = mp.remember_mup_login(login)
                if self.mup_login_combo is not None:
                    self.mup_login_combo.configure(values=values)
            except Exception as exc:  # noqa: BLE001 —— 记忆失败不影响配置本身
                self.status_var.set("配置已保存；账号记忆写入失败：{}".format(exc))
                return True
        self.refresh_profiles(select=name)
        self.status_var.set("已保存（写入 WT 覆盖层，不改 MUP 原配置）。")
        return True

    def clone_current(self):
        if not self.current_profile:
            return
        base_name = str(self.current_profile.get("name") or "")
        new_name = simpledialog.askstring(
            "另存为副本", "新配置名：", initialvalue=base_name + " 沙箱副本", parent=self)
        if not new_name:
            return
        current_db = str(self.vars["db_database"].get() or "").strip()
        default_db = current_db + "_sandbox" if current_db and not current_db.endswith(
            ("_sandbox", "_test", "_verify")) else current_db
        new_db = simpledialog.askstring(
            "副本数据库", "副本数据库名（建议 *_sandbox / *_test，避免误写生产库）：",
            initialvalue=default_db, parent=self)
        if not new_db:
            return
        try:
            patch = self._patch_from_form()
            patch.setdefault("db", {})["database"] = str(new_db).strip()
            mp.clone_profile(base_name, str(new_name).strip(), patch)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("创建副本失败", str(exc), parent=self)
            return
        self.refresh_profiles(select=str(new_name).strip())
        self.status_var.set("已创建副本「{}」；点「应用并关闭」才会切换。".format(new_name))

    def reset_current(self):
        if not self.current_profile:
            return
        name = str(self.current_profile.get("name") or "")
        custom = self.current_profile.get("source") == "custom"
        prompt = ("删除自定义配置「{}」？此操作只删 WT 中的配置，不影响 MUP。".format(name)
                  if custom else "清除「{}」在 WT 中的覆盖，恢复 MUP 原值？".format(name))
        if not messagebox.askyesno("确认", prompt, parent=self):
            return
        try:
            if custom:
                mp.delete_profile(name)
            else:
                mp.reset_profile(name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("操作失败", str(exc), parent=self)
            return
        self.refresh_profiles()
        self.status_var.set("已删除配置。" if custom else "已恢复 MUP 默认值。")

    def test_current(self):
        if not self.current_profile or self._test_running:
            return
        try:
            patch = self._patch_from_form()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("表单有误", str(exc), parent=self)
            return
        profile = merge_profile_patch(self.current_profile, patch)
        self._test_running = True
        self._test_result = None
        self._test_error = ""
        self.btn_test.configure(state=tk.DISABLED)
        self.status_var.set("测试中…（数据库只读查询 / Vault 可达性 / MUP 安装 / HPC 地址）")

        def worker():
            try:
                self._test_result = mp.test_connection(profile)
            except Exception as exc:  # noqa: BLE001
                self._test_error = str(exc)
            finally:
                self._test_running = False

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, self._poll_test)

    def _poll_test(self):
        if self._test_running:
            self.after(150, self._poll_test)
            return
        self.btn_test.configure(state=tk.NORMAL)
        if self._test_error:
            self.status_var.set("连接测试失败：{}".format(self._test_error))
            return
        text = format_test_result(self._test_result)
        self.status_var.set(text.replace("\n", "    "))

    def apply_current(self):
        if not self.current_profile:
            return
        if not self.can_apply():
            messagebox.showwarning(
                "正在运行",
                "板块队列或自动化进程正在运行，不能中途切换连接配置。\n"
                "请等当前批次结束（或点「停止排队」）后再切换。",
                parent=self)
            return
        name = str(self.current_profile.get("name") or "")
        if not self.save_current():
            return
        try:
            mp.set_active(name)
            info = mp.apply_profile(name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("应用失败", str(exc), parent=self)
            return
        warning = str(info.get("warning") or "").strip()
        if warning:
            messagebox.showinfo("注意", warning, parent=self)
        if callable(self.on_applied):
            try:
                self.on_applied(info)
            except Exception:  # noqa: BLE001
                pass
        self.destroy()


def open_dialog(parent, *, on_applied: Callable[[dict], None] | None = None,
                can_apply: Callable[[], bool] | None = None,
                theme: dict | None = None,
                extra_tabs: list[tuple[str, Callable[[tk.Frame], None]]] | None = None,
                initial_tab: int = 0) -> MupProfileDialog | None:
    """启动器/控制台共用入口。模块不可用时提示并返回 None。"""
    if mp is None:
        try:
            messagebox.showerror("连接配置", "mup_profiles 模块不可用。", parent=parent)
        except Exception:  # noqa: BLE001
            pass
        return None
    return MupProfileDialog(
        parent, on_applied=on_applied, can_apply=can_apply, theme=theme,
        extra_tabs=extra_tabs, initial_tab=initial_tab)


if __name__ == "__main__":  # 允许单独打开调试（正常入口在启动器工具条）
    root = tk.Tk()
    root.withdraw()
    dlg = MupProfileDialog(root)
    dlg.protocol("WM_DELETE_WINDOW", lambda: (dlg.destroy(), root.destroy()))
    root.mainloop()
