# encoding: utf-8
"""MUP 发送控制台 —— 总控台里的 GUI 发送入口（CFD 重算 / 综合计算）。

定位
----
  · 只做三件事：**表单收集 → 参数校验/二次确认 → 后台调用**
    ``mup_send_host.run_send``，结果渲染成人类可读报告并落 receipt。
  · 默认 dry-run（只读预检）；apply 必须两次确认（普通确认 + 生产库追加确认）。
  · 模块导入不创建任何 Tk 窗口；纯逻辑（`build_request` / `format_report` /
    `_execute` / `_confirm_apply`）全部可单测，不依赖 GUI。

红线
----
  · UI 里**不收集口令/连接串**：数据库凭据走 `MUP_SEND_CONN` / `MUP_SB_CONN`
    或 `MUP_SQL_USER` + `MUP_SQL_PASSWORD_FILE`；HPC 口令走 `MUP_HPC_PW` /
    `MUP_HPC_PW_FILE`；vault 走 `MUP_SEND_VAULT_URI` / `MUP_VAULT_URI`；
    MUP 目录走 `MUP_SEND_MUP_DIR` / `MUP_INSTALL_DIR`。界面只显示只读说明。
  · 表单值只留在内存，不写任何配置文件/日志。
  · 运行线程不强杀：宿主有自己的超时；关闭窗口只提示，不终止后台发送。
  · 源码保持 Python 3.8 兼容（内网便携环境），不使用 3.10+ 语法。
"""
from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

import mup_send_host as msh
import mup_sql

# tkinter 只用于 main()；导入失败（无 GUI 的服务器/测试环境）不影响纯逻辑。
try:
    import tkinter as tk
    from tkinter import filedialog
    try:
        import wt_msgbox as messagebox
    except ImportError:  # 独立运行时（脚本目录不在仓库根）回退原生消息框
        from tkinter import messagebox
except Exception:  # noqa: BLE001 —— 无 Tk 时模块仍可被测试 import
    tk = None
    filedialog = None
    messagebox = None

__all__ = [
    "KIND_LABELS",
    "MODE_LABELS",
    "CONSOLE_TITLE",
    "ENV_HELP_LINES",
    "default_receipt_path",
    "default_log_path",
    "profile_defaults",
    "build_request",
    "run_kwargs",
    "format_report",
    "result_status_text",
    "write_receipt",
    "_execute",
    "_confirm_apply",
    "main",
]

CONSOLE_TITLE = "MUP 发送计算（CFD / 综合）"

KIND_LABELS = {
    msh.KIND_CFD: "CFD 重算",
    msh.KIND_WRA: "综合计算",
}
MODE_LABELS = {
    msh.MODE_DRY_RUN: "dry-run（只读预检）",
    msh.MODE_NOSUBMIT: "nosubmit（只装配，不提交）",
    msh.MODE_APPLY: "apply（真实发送）",
}

ENV_HELP_LINES = (
    "连接配置：点「连接配置…」切换数据库/Vault/HPC；库名与 MUP 登录名会自动预填",
    "数据库凭据：MUP_SEND_CONN / MUP_SB_CONN，或 MUP_SQL_USER + MUP_SQL_PASSWORD_FILE",
    "HPC 口令：MUP_HPC_PW / MUP_HPC_PW_FILE",
    "vault：MUP_SEND_VAULT_URI / MUP_VAULT_URI",
    "MUP 目录：MUP_SEND_MUP_DIR 或 MUP_INSTALL_DIR",
)

POLL_INTERVAL_MS = 200
_REQUIRED_FIELDS = (
    ("db", "数据库名"),
    ("case", "Case"),
    ("subject", "Subject"),
    ("login", "MUP 登录名"),
)


# ---------------------------------------------------------------------------
# 纯逻辑：默认路径 / 请求构造 / 报告渲染
# ---------------------------------------------------------------------------
def _stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def default_receipt_path(stamp=None):
    """默认 receipt 路径：系统临时目录下的 `mup_send_receipt_<时间戳>.json`。"""
    return os.path.join(tempfile.gettempdir(),
                        "mup_send_receipt_{}.json".format(stamp or _stamp()))


def default_log_path(stamp=None):
    """默认宿主日志路径：系统临时目录下的 `mup_send_host_<时间戳>.log`。"""
    return os.path.join(tempfile.gettempdir(),
                        "mup_send_host_{}.log".format(stamp or _stamp()))


def profile_defaults():
    """当前 MUP 连接配置的界面默认值：库名 / MUP 登录名 / 显示标签。

    只读 `mup_profiles`（其本身不读 Password 节点）；模块不可用时返回空值，
    控制台仍可手工填写。口令不会出现在这里。
    """
    empty = {"name": "", "db": "", "login": "", "supported": True}
    try:
        import mup_profiles
        profile = mup_profiles.active_profile()
    except Exception:  # noqa: BLE001
        return empty
    db = profile.get("db") or {}
    mup = profile.get("mup") or {}
    return {
        "name": str(profile.get("name") or ""),
        "db": str(db.get("database") or ""),
        "login": str(mup.get("login") or ""),
        "supported": bool(db.get("supported", True)),
    }


def _positive_float(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("{} 必须是数字：{!r}".format(name, value))
    if number <= 0:
        raise ValueError("{} 必须大于 0：{!r}".format(name, value))
    return number


def build_request(kind, db, case, subject, login, mode,
                  timeout_min=240.0, poll_seconds=20.0,
                  receipt_path=None, log_path=None, insecure_tls=False):
    """校验并归一表单值，返回调用参数。

    返回值里除 `receipt_path`（GUI 落盘用，`run_send` 不认识）之外，其余键
    可直接作为 `run_send(**kwargs)` 的关键字；传参时请用 `run_kwargs()`。

    非法 kind/mode、必填字段为空、超时/轮询非正数一律抛 `ValueError`。
    """
    kind_norm = str(kind or "").strip().lower()
    if kind_norm not in (msh.KIND_CFD, msh.KIND_WRA):
        raise ValueError("类型必须是 {} / {}，收到 {!r}".format(
            msh.KIND_CFD, msh.KIND_WRA, kind))
    mode_norm = str(mode or "").strip().lower()
    if mode_norm not in (msh.MODE_DRY_RUN, msh.MODE_NOSUBMIT, msh.MODE_APPLY):
        raise ValueError("模式必须是 dry-run / nosubmit / apply，收到 {!r}".format(mode))

    values = {
        "db": str(db or "").strip(),
        "case": str(case or "").strip(),
        "subject": str(subject or "").strip(),
        "login": str(login or "").strip(),
    }
    for key, label in _REQUIRED_FIELDS:
        if not values[key]:
            raise ValueError("{} 不能为空".format(label))

    stamp = _stamp()
    receipt = str(receipt_path or "").strip() or default_receipt_path(stamp)
    log_file = str(log_path or "").strip() or default_log_path(stamp)
    return {
        "kind": kind_norm,
        "db": values["db"],
        "case": values["case"],
        "subject": values["subject"],
        "login": values["login"],
        "mode": mode_norm,
        "timeout_min": _positive_float(timeout_min, "超时分钟"),
        "poll_seconds": _positive_float(poll_seconds, "轮询秒数"),
        "insecure_tls": bool(insecure_tls),
        "log_path": log_file,
        "receipt_path": receipt,
    }


def run_kwargs(request):
    """剥掉 GUI 专用键，返回可展开给 `run_send` 的 kwargs 副本。"""
    kwargs = dict(request)
    kwargs.pop("receipt_path", None)
    return kwargs


def _paren(name):
    text = str(name or "").strip()
    return "（{}）".format(text) if text else ""


def format_report(receipt):
    """把 receipt 渲染成人类可读多行文本（预检逐项 [OK]/[NG] + 结论 + 路径）。"""
    if not isinstance(receipt, dict):
        return "（receipt 缺失或格式非法：{}）".format(type(receipt).__name__)
    kind = str(receipt.get("kind") or "")
    lines = ["[发送 {}] db={}".format(
        KIND_LABELS.get(kind, kind or "?"), receipt.get("db") or "-")]

    case = receipt.get("case") or {}
    subject = receipt.get("subject") or {}
    lines.append("  case    = {} {}".format(
        case.get("id") or "-", _paren(case.get("name"))))
    lines.append("  subject = {} {}".format(
        subject.get("compId") or subject.get("analysisId") or "-",
        _paren(subject.get("name"))))

    pre = receipt.get("preflight") or {}
    lines.append("预检：{}".format("通过" if pre.get("ok") else "未通过"))
    checks = pre.get("checks") or []
    for check in checks:
        mark = "OK" if check.get("ok") else "NG"
        line = "  [{}] {} = {}".format(
            mark, check.get("name") or "?", check.get("value"))
        if check.get("detail"):
            line += " —— " + str(check.get("detail"))
        lines.append(line)
    if not checks:
        lines.append("  （无预检项）")

    lines.append("结果：ok={} exitCode={} reason={}".format(
        receipt.get("ok"), receipt.get("exitCode"), receipt.get("reason")))

    host = receipt.get("host") or {}
    # dry-run 不调宿主：exe 只是默认路径，没有 startedAt/log/events 时整块不显示，
    # 避免出现「宿主 exe=… 用时=-s」这种让人误以为已经调过宿主的行。
    if host.get("startedAt") or host.get("logPath") or host.get("eventsPath"):
        elapsed = host.get("elapsedSec")
        lines.append("宿主：exe={} 用时={}s".format(
            host.get("exe") or "-",
            "-" if elapsed is None else elapsed))
        if host.get("logPath"):
            lines.append("  log={}".format(host.get("logPath")))
        if host.get("eventsPath"):
            lines.append("  events={}".format(host.get("eventsPath")))

    warnings = receipt.get("warnings") or []
    if warnings:
        lines.append("警告：")
        for warning in warnings:
            lines.append("  [WARN] {}".format(warning))

    if receipt.get("redacted"):
        lines.append("（receipt 已脱敏：不含口令与连接串）")
    return "\n".join(lines)


def result_status_text(receipt, mode):
    """把「ok + 模式」翻译成操作员能直读的状态（避免把 nosubmit 当已发送）。"""
    ok = bool(receipt.get("ok")) if isinstance(receipt, dict) else False
    if not ok:
        return "未通过 / 失败"
    if mode == msh.MODE_DRY_RUN:
        return "预检通过（未发送）"
    if mode == msh.MODE_NOSUBMIT:
        return "装配完成（未提交）"
    return "发送完成"


def write_receipt(receipt, path):
    """把 receipt JSON 写入 `path`（自动建父目录）；返回落盘路径。"""
    target = Path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    return str(target)


# ---------------------------------------------------------------------------
# 纯逻辑：执行 / 二次确认（GUI 的线程与弹窗都从这里拆出去，便于单测）
# ---------------------------------------------------------------------------
def _execute(request, runner, on_done):
    """执行一次发送并把结果交给 `on_done(receipt, error)`；本函数不抛异常。

    `runner` 通常是 `mup_send_host.run_send`（测试注入假函数）。返回 receipt
    或 None（异常时）。
    """
    try:
        receipt = runner(**run_kwargs(request))
    except Exception as exc:  # noqa: BLE001 —— 异常必须回到 UI，不能静默
        on_done(None, exc)
        return None
    on_done(receipt, None)
    return receipt


def _confirm_apply(request, ask, is_prod=None):
    """apply 的二次确认（可选生产库第三道）。

    `ask(title, message)` 返回 bool，通常是 `messagebox.askyesno`。非 apply
    直接返回 True；任一道确认拒绝即返回 False，调用方不得再启动 runner。
    """
    if request.get("mode") != msh.MODE_APPLY:
        return True
    kind_label = KIND_LABELS.get(request.get("kind"), request.get("kind") or "")
    first = (
        "即将真实发送到 MUP（apply 模式，会写计算状态并提交集群）。\n\n"
        "数据库：{}\n类型：{}\nSubject：{}\n\n确认继续？".format(
            request.get("db"), kind_label, request.get("subject")))
    if not ask("确认真实发送", first):
        return False
    prod_check = is_prod if is_prod is not None else mup_sql.is_prod_db
    if prod_check(request.get("db")):
        second = (
            "目标库 {!r} 命中生产库名单（MUP_PROD_DBS）。\n"
            "发送会真实写库并占用集群作业，请再次确认。\n\n"
            "确定在生产库 {!r} 上发送 {}？".format(
                request.get("db"), request.get("db"), kind_label))
        return bool(ask("生产库警告", second))
    return True


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class MupSendConsole(object):
    """主窗口：表单 + 只读凭据说明 + 运行状态 + 报告文本。"""

    def __init__(self, root):
        self.root = root
        self.queue = queue.Queue()
        self._running = False
        self._last_request = None
        self._last_receipt = None

        self.kind_var = tk.StringVar(value=msh.KIND_CFD)
        self.mode_var = tk.StringVar(value=msh.MODE_DRY_RUN)
        self.db_var = tk.StringVar()
        self.case_var = tk.StringVar()
        self.subject_var = tk.StringVar()
        self.login_var = tk.StringVar()
        self.profile_var = tk.StringVar(value="")
        self.timeout_var = tk.StringVar(value=str(int(msh.DEFAULT_TIMEOUT_MIN)))
        self.poll_var = tk.StringVar(value=str(int(msh.DEFAULT_POLL_SECONDS)))
        self.receipt_var = tk.StringVar(value=default_receipt_path())
        self.log_var = tk.StringVar(value=default_log_path())
        self.status_var = tk.StringVar(value="状态：就绪（默认 dry-run，只读预检）")

        self._refresh_profile_label()
        self._prefill_from_profile()
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 布局 ---------------------------------------------------------
    def _build(self):
        self.root.title(CONSOLE_TITLE)
        self.root.geometry("900x720")
        self.root.minsize(780, 600)
        try:
            self.root.configure(bg="#f5f7fb")
        except Exception:  # noqa: BLE001
            pass

        outer = tk.Frame(self.root, padx=10, pady=8)
        outer.pack(fill=tk.BOTH, expand=True)

        form = tk.LabelFrame(outer, text=" 发送参数 ", padx=8, pady=8)
        form.pack(fill=tk.X)
        for col in (1, 3):
            form.columnconfigure(col, weight=1)

        row = [0]

        def next_row():
            value = row[0]
            row[0] += 1
            return value

        tk.Label(form, text="类型").grid(row=next_row(), column=0, sticky="w", pady=2)
        kind_box = tk.Frame(form)
        kind_box.grid(row=row[0] - 1, column=1, sticky="w")
        for value in (msh.KIND_CFD, msh.KIND_WRA):
            tk.Radiobutton(kind_box, text=KIND_LABELS[value], value=value,
                           variable=self.kind_var).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(form, text="MUP 登录名").grid(row=row[0] - 1, column=2, sticky="w", padx=(12, 4))
        tk.Entry(form, textvariable=self.login_var).grid(
            row=row[0] - 1, column=3, sticky="ew", pady=2)

        tk.Label(form, text="连接配置").grid(row=next_row(), column=0, sticky="w", pady=2)
        tk.Label(form, textvariable=self.profile_var, anchor="w", fg="#1e40af").grid(
            row=row[0] - 1, column=1, sticky="w", pady=2)
        tk.Button(form, text="连接配置…", command=self._open_profile_dialog).grid(
            row=row[0] - 1, column=2, columnspan=2, sticky="w", padx=(12, 0))

        tk.Label(form, text="数据库名").grid(row=next_row(), column=0, sticky="w", pady=2)
        tk.Entry(form, textvariable=self.db_var).grid(
            row=row[0] - 1, column=1, sticky="ew", pady=2)
        tk.Label(form, text="Case").grid(row=row[0] - 1, column=2, sticky="w", padx=(12, 4))
        tk.Entry(form, textvariable=self.case_var).grid(
            row=row[0] - 1, column=3, sticky="ew", pady=2)

        tk.Label(form, text="Subject").grid(row=next_row(), column=0, sticky="w", pady=2)
        subject_entry = tk.Entry(form, textvariable=self.subject_var)
        subject_entry.grid(row=row[0] - 1, column=1, columnspan=3, sticky="ew", pady=2)
        tk.Label(
            form,
            text="CFD 填 ComputationObject.Id；综合填 Id / ComputationObject_Id / 名称",
            fg="#555555",
        ).grid(row=next_row(), column=1, columnspan=3, sticky="w")

        tk.Label(form, text="模式").grid(row=next_row(), column=0, sticky="w", pady=2)
        mode_box = tk.Frame(form)
        mode_box.grid(row=row[0] - 1, column=1, columnspan=3, sticky="w")
        for value in (msh.MODE_DRY_RUN, msh.MODE_NOSUBMIT, msh.MODE_APPLY):
            tk.Radiobutton(mode_box, text=MODE_LABELS[value], value=value,
                           variable=self.mode_var).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(form, text="超时分钟").grid(row=next_row(), column=0, sticky="w", pady=2)
        tk.Entry(form, textvariable=self.timeout_var, width=10).grid(
            row=row[0] - 1, column=1, sticky="w", pady=2)
        tk.Label(form, text="轮询秒数").grid(row=row[0] - 1, column=2, sticky="w", padx=(12, 4))
        tk.Entry(form, textvariable=self.poll_var, width=10).grid(
            row=row[0] - 1, column=3, sticky="w", pady=2)

        tk.Label(form, text="receipt 路径").grid(row=next_row(), column=0, sticky="w", pady=2)
        tk.Entry(form, textvariable=self.receipt_var).grid(
            row=row[0] - 1, column=1, columnspan=2, sticky="ew", pady=2)
        tk.Button(form, text="浏览…", command=self._browse_receipt).grid(
            row=row[0] - 1, column=3, sticky="w", padx=(4, 0))

        tk.Label(form, text="日志路径").grid(row=next_row(), column=0, sticky="w", pady=2)
        tk.Entry(form, textvariable=self.log_var).grid(
            row=row[0] - 1, column=1, columnspan=2, sticky="ew", pady=2)
        tk.Button(form, text="浏览…", command=self._browse_log).grid(
            row=row[0] - 1, column=3, sticky="w", padx=(4, 0))

        help_box = tk.LabelFrame(outer, text=" 凭据来源（只读：界面不收集口令/连接串） ",
                                 padx=8, pady=6)
        help_box.pack(fill=tk.X, pady=(8, 0))
        for line in ENV_HELP_LINES:
            tk.Label(help_box, text="• " + line, anchor="w", justify=tk.LEFT,
                     fg="#334155").pack(fill=tk.X)

        action = tk.Frame(outer)
        action.pack(fill=tk.X, pady=(8, 4))
        self.run_button = tk.Button(action, text="运行", width=12,
                                    command=self._on_run)
        self.run_button.pack(side=tk.LEFT)
        self.log_button = tk.Button(action, text="打开日志", state=tk.DISABLED,
                                    command=self._open_log)
        self.log_button.pack(side=tk.LEFT, padx=(8, 0))
        self.receipt_button = tk.Button(action, text="打开 receipt", state=tk.DISABLED,
                                        command=self._open_receipt)
        self.receipt_button.pack(side=tk.LEFT, padx=(8, 0))
        self.close_button = tk.Button(action, text="取消 / 关闭", command=self._on_close)
        self.close_button.pack(side=tk.RIGHT)

        tk.Label(outer, textvariable=self.status_var, anchor="w",
                 fg="#1e40af").pack(fill=tk.X, pady=(2, 4))

        text_box = tk.Frame(outer)
        text_box.pack(fill=tk.BOTH, expand=True)
        scrollbar = tk.Scrollbar(text_box)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.result_text = tk.Text(text_box, wrap=tk.WORD, height=18,
                                   yscrollcommand=scrollbar.set)
        self.result_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.config(command=self.result_text.yview)
        self.result_text.insert("1.0", "填写参数后点「运行」。默认 dry-run 只做只读预检。\n")
        self.result_text.config(state=tk.DISABLED)

    # ---- 路径选择 -----------------------------------------------------
    def _browse_receipt(self):
        path = filedialog.asksaveasfilename(
            title="选择 receipt 落盘路径", defaultextension=".json",
            filetypes=[("JSON", "*.json"), ("全部文件", "*.*")],
            initialfile=os.path.basename(self.receipt_var.get() or "receipt.json"))
        if path:
            self.receipt_var.set(path)

    def _browse_log(self):
        path = filedialog.asksaveasfilename(
            title="选择宿主日志路径", defaultextension=".log",
            filetypes=[("日志", "*.log"), ("全部文件", "*.*")],
            initialfile=os.path.basename(self.log_var.get() or "mup_send_host.log"))
        if path:
            self.log_var.set(path)

    # ---- 运行 ---------------------------------------------------------
    def _collect_request(self):
        try:
            return build_request(
                self.kind_var.get(), self.db_var.get(), self.case_var.get(),
                self.subject_var.get(), self.login_var.get(), self.mode_var.get(),
                timeout_min=self.timeout_var.get(),
                poll_seconds=self.poll_var.get(),
                receipt_path=self.receipt_var.get(),
                log_path=self.log_var.get())
        except ValueError as exc:
            messagebox.showerror("参数不合法", str(exc), parent=self.root)
            return None

    def _on_run(self):
        if self._running:
            return
        request = self._collect_request()
        if request is None:
            return
        if not _confirm_apply(
                request,
                lambda title, message: messagebox.askyesno(
                    title, message, parent=self.root, default=messagebox.NO)):
            self._write_text("已取消：未通过 apply 二次确认，未调用发送。\n")
            self.status_var.set("状态：已取消（未发送）")
            return

        self._last_request = request
        self._last_receipt = None
        self._set_running(True)
        self.status_var.set("状态：运行中（{}）…".format(MODE_LABELS.get(
            request["mode"], request["mode"])))
        self._write_text(
            "开始执行：{} / db={} / mode={}\n".format(
                KIND_LABELS.get(request["kind"], request["kind"]),
                request["db"], request["mode"]))
        self._log_button_state(False)
        self._receipt_button_state(False)

        def done(receipt, error):
            self.queue.put((receipt, error))

        worker = threading.Thread(
            target=_execute, args=(request, msh.run_send, done), daemon=True)
        worker.start()
        self.root.after(POLL_INTERVAL_MS, self._poll)

    def _poll(self):
        try:
            receipt, error = self.queue.get_nowait()
        except queue.Empty:
            if self._running:
                self.root.after(POLL_INTERVAL_MS, self._poll)
            return
        self._finish(receipt, error)

    def _finish(self, receipt, error):
        request = self._last_request or {}
        self._set_running(False)
        if error is not None:
            self.status_var.set("状态：运行失败")
            self._write_text("运行失败：{}\n".format(error))
            messagebox.showerror("发送失败", str(error), parent=self.root)
            return

        self._last_receipt = receipt
        lines = [format_report(receipt)]
        receipt_path = request.get("receipt_path")
        if receipt_path:
            try:
                written = write_receipt(receipt, receipt_path)
                lines.append("receipt 已写入：{}".format(written))
            except Exception as exc:  # noqa: BLE001 —— 落盘失败不影响报告展示
                lines.append("receipt 写入失败：{}".format(exc))
                messagebox.showwarning("receipt 未保存", str(exc), parent=self.root)
        self._write_text("\n".join(lines) + "\n")

        self.status_var.set("状态：{} ｜ exitCode={}".format(
            result_status_text(receipt, request.get("mode")),
            receipt.get("exitCode") if isinstance(receipt, dict) else "?"))
        log_path = ((receipt.get("host") or {}).get("logPath")
                    if isinstance(receipt, dict) else None) or request.get("log_path")
        self._log_button_state(bool(log_path) and os.path.isfile(log_path))
        self._receipt_button_state(bool(receipt_path) and os.path.isfile(receipt_path))

    # ---- 小工具 -------------------------------------------------------
    def _set_running(self, running):
        self._running = bool(running)
        self.run_button.config(state=tk.DISABLED if running else tk.NORMAL)

    def _log_button_state(self, enabled):
        self.log_button.config(state=tk.NORMAL if enabled else tk.DISABLED)

    def _receipt_button_state(self, enabled):
        self.receipt_button.config(state=tk.NORMAL if enabled else tk.DISABLED)

    def _write_text(self, text):
        self.result_text.config(state=tk.NORMAL)
        self.result_text.insert(tk.END, text)
        self.result_text.see(tk.END)
        self.result_text.config(state=tk.DISABLED)

    def _open_path(self, path):
        if not path or not os.path.isfile(path):
            messagebox.showinfo("提示", "文件尚不存在：\n{}".format(path or "（空）"),
                                parent=self.root)
            return
        try:
            os.startfile(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打开失败", "无法打开：\n{}\n\n{}".format(path, exc),
                                 parent=self.root)

    def _open_log(self):
        path = None
        if isinstance(self._last_receipt, dict):
            path = (self._last_receipt.get("host") or {}).get("logPath")
        if not path and self._last_request:
            path = self._last_request.get("log_path")
        self._open_path(path)

    def _open_receipt(self):
        path = (self._last_request or {}).get("receipt_path")
        self._open_path(path)

    # ---- 连接配置（与启动器共用同一份 mup_profiles）----------------------
    def _refresh_profile_label(self):
        info = profile_defaults()
        if not info.get("name"):
            self.profile_var.set("(未配置，可手工填库名)")
            return
        text = "{} · {}".format(info["name"], info.get("db") or "?")
        self.profile_var.set(("⚠ 不支持 · " if not info.get("supported", True) else "") + text)

    def _prefill_from_profile(self, overwrite=False):
        info = profile_defaults()
        if info.get("db") and (overwrite or not self.db_var.get().strip()):
            self.db_var.set(info["db"])
        if info.get("login") and (overwrite or not self.login_var.get().strip()):
            self.login_var.set(info["login"])

    def _open_profile_dialog(self):
        try:
            from wt_mup_profile_dialog import open_dialog
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("连接配置", "对话框模块不可用：{}".format(exc),
                                 parent=self.root)
            return

        def on_applied(info):
            self._refresh_profile_label()
            self._prefill_from_profile(overwrite=True)
            info = info or {}
            self.status_var.set("已切换连接配置：{}（库：{}）".format(
                info.get("name") or "?", (info.get("db") or {}).get("database") or "?"))

        open_dialog(self.root, on_applied=on_applied,
                    can_apply=lambda: not self._running, theme=None)

    def show_startup_note(self, result):
        """main() 加载配置后的提示：状态栏一行，不弹窗。"""
        result = result or {}
        error = str(result.get("error") or "").strip()
        if error:
            self.status_var.set("⚠ 连接配置未加载：{}".format(error))
            return
        if not result.get("name"):
            return
        text = "连接配置：{}（库：{}）".format(
            result.get("name"), (result.get("db") or {}).get("database") or "?")
        note = str(result.get("note") or "").strip()
        if note:
            text = note + "；" + text
        self.status_var.set(text)

    def _on_close(self):
        if self._running:
            if not messagebox.askyesno(
                    "发送仍在运行",
                    "后台发送仍在运行。关闭窗口不会终止它（宿主有自己的超时），"
                    "关闭后将看不到本次结果。\n\n确定关闭窗口？",
                    parent=self.root, default=messagebox.NO):
                return
        self.root.destroy()


def main():
    """GUI 入口；只有这里创建 Tk 窗口。"""
    if tk is None:
        sys.stderr.write("tkinter 不可用，无法启动 MUP 发送控制台。\n")
        return 2
    startup = {}
    try:
        import mup_profiles
        startup = mup_profiles.apply_startup_profile()
    except Exception as exc:  # noqa: BLE001 —— 配置加载失败不阻断控制台
        startup = {"error": str(exc)}
    root = tk.Tk()
    console = MupSendConsole(root)
    try:
        console.show_startup_note(startup)
    except Exception:  # noqa: BLE001
        pass
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
