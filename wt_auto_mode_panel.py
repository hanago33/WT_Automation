# encoding: utf-8
"""总控台自动模式设置标签页（嵌入「连接配置」对话框）。

字段与原「自动设置」弹窗一致：工作目录、目标库/vault、监听地址/端口、
平台可达基址、简单联调 key、执行策略与等待上限/优先级。配置仍写入本机
``logs/wt_auto_mode.json``（``logs/`` 已 gitignore）；本模块不把任何密钥
写进仓库。
"""

import tkinter as tk
from tkinter import messagebox, ttk

import wt_auto_mode
import wt_dpi


def build_auto_mode_tab(app, parent, error=""):
    """在 ``parent`` 内构建自动模式设置页。

    保存成功后启动/重启自动模式服务、刷新总控台开关与遮罩，并关闭所在
    对话框（即「连接配置」窗口）。
    """
    theme = getattr(app, "theme", {}) or {}
    bg = theme.get("bg", "#f8fafc")
    text = theme.get("text", "#0f172a")
    muted = theme.get("muted", "#64748b")
    border = theme.get("border", "#e2e8f0")
    danger = theme.get("danger", "#dc2626")
    ctrl = app._auto_mode_controller()
    cfg = ctrl.config
    holder = parent.winfo_toplevel()

    frame = tk.Frame(parent, bg=bg)
    frame.pack(fill=tk.BOTH, expand=True, padx=18, pady=12)

    tk.Label(
        frame, text="自动模式：平台开始信号 → 自动全链构建",
        bg=bg, fg=text, font=("Microsoft YaHei UI", 14, "bold"), anchor="w",
    ).pack(fill=tk.X)
    tk.Label(
        frame,
        text="服务随开关启动；token / signing-secret / simple-key / 平台 API Key "
             "只保存在本机 logs/wt_auto_mode.json（logs/ 已 gitignore）。",
        bg=bg, fg=muted, font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left", wraplength=wt_dpi.scale(880),
    ).pack(fill=tk.X, pady=(2, 6))
    if error:
        tk.Label(
            frame, text=str(error), bg=bg, fg=danger,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w", justify="left", wraplength=wt_dpi.scale(880),
        ).pack(fill=tk.X, pady=(0, 4))

    vars_ = {}
    setattr(app, "_auto_mode_settings_vars", vars_)

    def _section(title):
        wrap = tk.Frame(frame, bg=bg)
        wrap.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            wrap, text=title, bg=bg, fg=theme.get("text_secondary", "#334155"),
            font=("Microsoft YaHei UI", 10, "bold"), anchor="w",
        ).pack(fill=tk.X, pady=(0, 2))
        body = tk.Frame(wrap, bg=bg)
        body.pack(fill=tk.X)
        return body

    def _entry(section, key, label, value="", browse=False, hint="",
               secret=False):
        row = tk.Frame(section, bg=bg)
        row.pack(fill=tk.X, pady=(2, 0))
        tk.Label(
            row, text=label, bg=bg, fg=text, width=22, anchor="w",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        var = tk.StringVar(value=str(value or ""))
        vars_[key] = var
        tk.Entry(
            row, textvariable=var, font=("Microsoft YaHei UI", 9),
            relief=tk.FLAT, highlightthickness=1, highlightbackground=border,
            bg="#ffffff", fg=text, show=("*" if secret else ""),
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
        if browse:
            def _browse(v=var):
                chosen = app._simple_pick_directory(
                    initial_dir=v.get(), title="选择 WT Automation 工作目录",
                    require_project_dir=False, parent=holder)
                if chosen:
                    v.set(chosen)

            tk.Button(
                row, text="浏览…", command=_browse,
                bg=theme.get("secondary_active", "#e2e8f0"), fg=text,
                relief=tk.FLAT, padx=10, pady=2, cursor="hand2",
                font=("Microsoft YaHei UI", 8),
                activebackground=theme.get("border_dark", "#cbd5e1"),
            ).pack(side=tk.LEFT, padx=(6, 0))
        if hint:
            tk.Label(
                section, text=hint, bg=bg, fg=muted,
                font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                wraplength=wt_dpi.scale(800),
            ).pack(fill=tk.X, pady=(0, 1))

    db_default = str(cfg.target_db or "").strip()
    if not db_default:
        db_var = getattr(app, "wizard_db_var", None)
        if db_var is not None:
            db_default = str(db_var.get() or "").strip()
    vault_default = str(cfg.target_vault or "").strip()
    if not vault_default:
        vault_var = getattr(app, "wizard_vault_var", None)
        if vault_var is not None:
            vault_default = str(vault_var.get() or "").strip()

    storage = _section("① 工作区与目标库")
    _entry(
        storage, "workspace", "WT Automation 工作目录",
        cfg.workspace_root or wt_auto_mode.DEFAULT_WORKSPACE, browse=True,
        hint="<工作目录>/<工程名>-v<版本>/ 下保存 00-原始输入、03-WT输入、"
             "04-WT输出；任务状态在 _任务/。")
    _entry(
        storage, "db", "目标 MUP 库", db_default,
        hint="自动模式允许写主库；同名工程/站点会在提交时拒绝。")
    _entry(
        storage, "vault", "目标 vault", vault_default,
        hint="保持现有 ftp:// 内网地址或本地路径。")

    service = _section("② 服务与平台联调")
    _entry(service, "host", "监听地址", cfg.host or "0.0.0.0",
           hint="HTTP 服务监听地址（自动模式开启后拉起）。")
    _entry(service, "port", "监听端口", cfg.port or 8770)
    _entry(service, "public_base_url", "平台可达基址（可选）",
           cfg.public_base_url,
           hint="如 http://<执行机IP>:8770；留空按本机内网 IP 推导。")
    _entry(service, "simple_key", "平台简单联调 key", cfg.simple_key,
           hint="平台 POST /simple/jobs?key=...，结果固定链接也用它。")
    _entry(
        service, "platform_base_url", "平台 API 基址（BASE_URL）",
        cfg.platform_base_url,
        hint="平台开放接口基址，如 http://<平台地址>；实际调用 "
             "{BASE_URL}/open/v1/...（文件清单/下载/上传/任务）。")
    _entry(
        service, "platform_api_key", "平台 X-API-Key", cfg.platform_api_key,
        secret=True,
        hint="平台开放接口鉴权密钥（请求头 X-API-Key）；只保存在本机配置。")
    _entry(
        service, "notify_token", "信号校验 X-Notify-Token（可选）",
        cfg.notify_token, secret=True,
        hint="平台 POST /platform/signal 携带；留空则不校验该请求头。")

    policy = _section("③ 执行策略")
    opts = tk.Frame(policy, bg=bg)
    opts.pack(fill=tk.X, pady=(2, 2))
    prod_var = tk.BooleanVar(value=bool(cfg.allow_production_write))
    dry_var = tk.BooleanVar(value=bool(cfg.dry_run_first))
    skip_var = tk.BooleanVar(value=bool(cfg.skip_mapping_wait))
    corrected_var = tk.BooleanVar(value=bool(cfg.platform_fetch_corrected))
    matrix_var = tk.BooleanVar(value=bool(cfg.platform_fetch_matrix))
    for label, var in (
            ("允许写入主库", prod_var),
            ("先 dry-run 再正式写库", dry_var),
            ("跳过等待综合4 Mapping", skip_var)):
        tk.Checkbutton(
            opts, text=label, variable=var, bg=bg, fg=text,
            selectcolor="#ffffff", activebackground=bg, activeforeground=text,
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 14))
    platform_opts = tk.Frame(policy, bg=bg)
    platform_opts.pack(fill=tk.X, pady=(0, 2))
    for label, var in (
            ("自动提交平台订正测风数据任务", corrected_var),
            ("自动提交平台湍流矩阵任务", matrix_var)):
        tk.Checkbutton(
            platform_opts, text=label, variable=var, bg=bg, fg=text,
            selectcolor="#ffffff", activebackground=bg, activeforeground=text,
            font=("Microsoft YaHei UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 14))
    timeout_row = tk.Frame(policy, bg=bg)
    timeout_row.pack(fill=tk.X, pady=(2, 0))
    tk.Label(
        timeout_row, text="CFD/综合等待上限（小时）",
        bg=bg, fg=text, font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side=tk.LEFT)
    timeout_var = tk.StringVar(
        value="{:g}".format(float(cfg.send_timeout_min or 1440) / 60.0))
    tk.Entry(
        timeout_row, textvariable=timeout_var, width=8,
        font=("Microsoft YaHei UI", 9), relief=tk.FLAT, highlightthickness=1,
        highlightbackground=border, bg="#ffffff", fg=text,
    ).pack(side=tk.LEFT, padx=(6, 12), ipady=2)
    priority_var = tk.StringVar(value=cfg.send_priority or "MEDIUM")
    tk.Label(
        timeout_row, text="作业优先级", bg=bg, fg=text,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side=tk.LEFT)
    ttk.Combobox(
        timeout_row, textvariable=priority_var, width=12, state="readonly",
        values=("VERYLOW", "LOW", "MEDIUM", "HIGH", "CRITICAL"),
        font=("Microsoft YaHei UI", 9),
    ).pack(side=tk.LEFT, padx=(6, 0))

    initial_status = ("服务运行中；保存将重启自动模式服务。" if ctrl.running
                      else "保存后将立即启动自动模式服务。")
    status_var = tk.StringVar(value=initial_status)
    status_label = tk.Label(
        frame, textvariable=status_var, bg=bg, fg=muted,
        font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
        wraplength=wt_dpi.scale(880),
    )
    status_label.pack(fill=tk.X, pady=(10, 0))
    actions = tk.Frame(frame, bg=bg)
    actions.pack(fill=tk.X, pady=(8, 0))

    def _fail(message):
        status_var.set(str(message))
        try:
            status_label.config(fg=danger)
        except Exception:  # noqa: BLE001
            pass

    def _save_and_start():
        try:
            new_cfg = wt_auto_mode.AutoModeConfig(**cfg.to_dict())
            new_cfg.workspace_root = str(vars_["workspace"].get() or "").strip()
            new_cfg.target_db = str(vars_["db"].get() or "").strip()
            new_cfg.target_vault = str(vars_["vault"].get() or "").strip()
            new_cfg.host = str(vars_["host"].get() or "").strip()
            new_cfg.port = int(str(vars_["port"].get() or "8770").strip())
            new_cfg.public_base_url = str(
                vars_["public_base_url"].get() or "").strip()
            new_cfg.simple_key = str(vars_["simple_key"].get() or "").strip()
            new_cfg.platform_base_url = str(
                vars_["platform_base_url"].get() or "").strip()
            new_cfg.platform_api_key = str(
                vars_["platform_api_key"].get() or "").strip()
            new_cfg.notify_token = str(
                vars_["notify_token"].get() or "").strip()
            new_cfg.allow_production_write = bool(prod_var.get())
            new_cfg.dry_run_first = bool(dry_var.get())
            new_cfg.skip_mapping_wait = bool(skip_var.get())
            new_cfg.platform_fetch_corrected = bool(corrected_var.get())
            new_cfg.platform_fetch_matrix = bool(matrix_var.get())
            new_cfg.send_timeout_min = max(
                1.0, float(str(timeout_var.get() or "24").strip()) * 60.0)
            new_cfg.send_priority = str(priority_var.get() or "MEDIUM")
            new_cfg.ensure_secrets()
            problems = new_cfg.validate()
            if problems:
                _fail("；".join(problems))
                return
        except Exception as exc:  # noqa: BLE001
            _fail("配置不合法：{}".format(exc))
            return
        try:
            if ctrl.running:
                latest = ctrl.snapshot().get("latest") or {}
                if str(latest.get("status") or "") in ("pending", "running"):
                    if not messagebox.askyesno(
                            "重启自动模式",
                            "自动模式仍有任务在排队/运行。保存并重启会停止"
                            "HTTP 服务并取消当前任务，确定继续吗？",
                            parent=holder):
                        status_var.set("已取消：未重启服务。")
                        return
                ctrl.stop()
            snap = ctrl.start(new_cfg)
        except Exception as exc:  # noqa: BLE001
            _fail("启动失败：{}".format(exc))
            return
        app.auto_mode_enabled = True
        try:
            app._save_launcher_state()
        except Exception:  # noqa: BLE001
            pass
        try:
            app._auto_mode_paint_toggle()
        except Exception:  # noqa: BLE001
            pass
        try:
            app._append_log(
                "自动模式已启动：{}".format(snap.get("submitUrl") or ""),
                tag="info")
        except Exception:  # noqa: BLE001
            pass
        try:
            holder.destroy()
        except Exception:  # noqa: BLE001
            pass

    save_text = "保存并重启" if ctrl.running else "保存并启动"
    tk.Button(
        actions, text=save_text, command=_save_and_start,
        bg=theme.get("primary", "#2563eb"), fg="#ffffff", relief=tk.FLAT,
        padx=18, pady=6, cursor="hand2",
        font=("Microsoft YaHei UI", 10, "bold"),
        activebackground=theme.get("primary_hover", "#1d4ed8"),
        activeforeground="#ffffff",
    ).pack(side=tk.RIGHT)
    tk.Button(
        actions, text="关闭", command=holder.destroy,
        bg=theme.get("secondary_active", "#e2e8f0"), fg=text, relief=tk.FLAT,
        padx=14, pady=6, cursor="hand2",
        font=("Microsoft YaHei UI", 9),
        activebackground=theme.get("border_dark", "#cbd5e1"),
    ).pack(side=tk.RIGHT, padx=(0, 8))
