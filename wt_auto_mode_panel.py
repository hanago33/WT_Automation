# encoding: utf-8
"""总控台自动模式设置标签页（嵌入「连接配置」对话框）。

布局按职责分成三张浅底色卡片：
  ① 工作区与目标库（蓝）
  ② 服务与平台联调（绿）：
       - 通用监听地址/端口/平台可达基址
       - 2A：HTTP URL 提交模式（simple_key）
       - 2B：平台开放接口 FilePathId 下载/上传（platform_base_url /
         platform_api_key / notify_token，以及 4.5/4.6 输入前置获取选项）
  ③ 执行策略（暖沙）：写库/试运行/Mapping 等待/计算超时与优先级

配置仍写入本机 ``logs/wt_auto_mode.json``（``logs/`` 已 gitignore）；本模块
不把任何密钥写进仓库。所有既有配置键名保持不变，保证读取旧配置兼容。
"""

import tkinter as tk
from tkinter import messagebox, ttk

import wt_auto_mode
import wt_dpi
import wt_theme


def build_auto_mode_tab(app, parent, error=""):
    """在 ``parent`` 内构建自动模式设置页。

    保存成功后启动/重启自动模式服务、刷新总控台开关与遮罩，并关闭所在
    对话框（即「连接配置」窗口）。
    """
    theme = getattr(app, "theme", {}) or {}
    bg = theme.get("bg", "#f8fafc")
    card_bg = theme.get("card", "#ffffff")
    text = theme.get("text", "#0f172a")
    muted = theme.get("muted", "#64748b")
    border = theme.get("border", "#e2e8f0")
    danger = theme.get("danger", "#dc2626")
    ctrl = app._auto_mode_controller()
    cfg = ctrl.config
    holder = parent.winfo_toplevel()

    frame = tk.Frame(parent, bg=bg)
    frame.pack(fill=tk.BOTH, expand=True, padx=18, pady=12)

    # ── 固定头部 ──────────────────────────────────────────────────────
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

    # ── 可滚动的卡片内容区（窗口较矮时仍能看到保存按钮）──────────────
    scroll_wrap = tk.Frame(frame, bg=bg)
    scroll_wrap.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
    canvas = tk.Canvas(
        scroll_wrap, bg=bg, highlightthickness=0, bd=0,
        height=wt_dpi.scale(640),
    )
    vbar = wt_theme.create_modern_scrollbar(
        scroll_wrap, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    vbar.pack(side=tk.RIGHT, fill=tk.Y)
    body = tk.Frame(canvas, bg=bg)
    body_id = canvas.create_window((0, 0), window=body, anchor="nw")

    def _on_body_configure(_event=None):
        try:
            canvas.configure(scrollregion=canvas.bbox("all"))
        except Exception:  # noqa: BLE001
            pass

    def _on_canvas_configure(event):
        try:
            canvas.itemconfigure(body_id, width=max(1, int(event.width)))
        except Exception:  # noqa: BLE001
            pass

    body.bind("<Configure>", _on_body_configure)
    canvas.bind("<Configure>", _on_canvas_configure)

    def _on_mousewheel(event):
        try:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta:
                canvas.yview_scroll(int(-1 * (delta / 120)), "units")
        except Exception:  # noqa: BLE001
            pass

    def _bind_mousewheel(widget):
        try:
            widget.bind("<MouseWheel>", _on_mousewheel, add="+")
        except Exception:  # noqa: BLE001
            pass
        try:
            for child in widget.winfo_children():
                _bind_mousewheel(child)
        except Exception:  # noqa: BLE001
            pass

    vars_ = {}
    rows = {}
    checkbuttons = {}
    setattr(app, "_auto_mode_settings_vars", vars_)
    setattr(app, "_auto_mode_settings_rows", rows)
    setattr(app, "_auto_mode_settings_checkbuttons", checkbuttons)

    cards = {}
    subcards = {}
    setattr(app, "_auto_mode_settings_cards", cards)
    setattr(app, "_auto_mode_settings_subcards", subcards)

    def _card(key, title, subtitle, tint_key, border_key):
        tint = theme.get(tint_key, card_bg)
        border_color = theme.get(border_key, border)
        card = tk.Frame(
            body, bg=tint, padx=wt_dpi.scale(16), pady=wt_dpi.scale(12),
            highlightthickness=1, highlightbackground=border_color,
        )
        card.pack(fill=tk.X, pady=(0, wt_dpi.scale(12)))
        cards[key] = card
        head = tk.Frame(card, bg=tint)
        head.pack(fill=tk.X, anchor="w")
        tk.Label(
            head, text=title, bg=tint, fg=text,
            font=("Microsoft YaHei UI", 11, "bold"), anchor="w",
        ).pack(side=tk.LEFT)
        if subtitle:
            tk.Label(
                head, text=subtitle, bg=tint, fg=muted,
                font=("Microsoft YaHei UI", 9), anchor="w",
            ).pack(side=tk.LEFT, padx=(wt_dpi.scale(10), 0))
        inner = tk.Frame(card, bg=tint)
        inner.pack(fill=tk.X, pady=(wt_dpi.scale(8), 0))
        return inner, tint

    def _subcard(parent_frame, key, badge_text, badge_tone, title, subtitle,
                 accent_color):
        sub_bg = card_bg
        wrap = tk.Frame(
            parent_frame, bg=sub_bg, padx=wt_dpi.scale(12),
            pady=wt_dpi.scale(10), highlightthickness=1,
            highlightbackground=theme.get("border", border),
        )
        wrap.pack(fill=tk.X, pady=(wt_dpi.scale(4), wt_dpi.scale(10)))
        subcards[key] = wrap
        accent = tk.Frame(wrap, bg=accent_color, height=wt_dpi.scale(3))
        accent.pack(fill=tk.X, pady=(0, wt_dpi.scale(6)))
        head = tk.Frame(wrap, bg=sub_bg)
        head.pack(fill=tk.X)
        tone_map = {
            "info": (theme.get("info_soft", "#e0f2fe"),
                     theme.get("info_text", "#075985")),
            "primary": (theme.get("primary_soft", "#dbeafe"),
                        theme.get("primary_text", "#1e40af")),
            "success": (theme.get("success_soft", "#d1fae5"),
                        theme.get("success_text", "#065f46")),
        }
        badge_bg, badge_fg = tone_map.get(badge_tone, tone_map["info"])
        tk.Label(
            head, text=badge_text, bg=badge_bg, fg=badge_fg,
            font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2,
        ).pack(side=tk.LEFT)
        tk.Label(
            head, text=title, bg=sub_bg, fg=text,
            font=("Microsoft YaHei UI", 10, "bold"), anchor="w",
        ).pack(side=tk.LEFT, padx=(wt_dpi.scale(8), 0))
        if subtitle:
            tk.Label(
                wrap, text=subtitle, bg=sub_bg, fg=muted,
                font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
                wraplength=wt_dpi.scale(760),
            ).pack(fill=tk.X, pady=(wt_dpi.scale(4), wt_dpi.scale(4)))
        inner = tk.Frame(wrap, bg=sub_bg)
        inner.pack(fill=tk.X)
        return inner

    def _entry(section, key, label, value="", browse=False, hint="",
               secret=False):
        section_bg = str(section.cget("bg"))
        row = tk.Frame(section, bg=section_bg)
        row.pack(fill=tk.X, pady=(wt_dpi.scale(2), 0))
        rows[key] = row
        tk.Label(
            row, text=label, bg=section_bg, fg=text, width=24, anchor="w",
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
                section, text=hint, bg=section_bg, fg=muted,
                font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                wraplength=wt_dpi.scale(800),
            ).pack(fill=tk.X, pady=(0, wt_dpi.scale(1)))

    def _checkbutton(section, key, label, var, pack_side=None, wrap=0):
        section_bg = str(section.cget("bg"))
        cb = tk.Checkbutton(
            section, text=label, variable=var, bg=section_bg, fg=text,
            selectcolor="#ffffff", activebackground=section_bg,
            activeforeground=text, font=("Microsoft YaHei UI", 9),
            cursor="hand2", anchor="w", justify="left",
            wraplength=wrap if wrap else 0,
        )
        if pack_side:
            cb.pack(side=pack_side, padx=(0, 14))
        else:
            cb.pack(fill=tk.X, pady=1)
        checkbuttons[key] = cb
        return cb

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

    # ── ① 工作区与目标库 ──────────────────────────────────────────────
    storage, _storage_bg = _card(
        "storage", "① 工作区与目标库",
        "输入/输出目录与目标 MUP 库、vault",
        "card_step1", "card_step1_border",
    )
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

    # ── ② 服务与平台联调 ──────────────────────────────────────────────
    service, service_bg = _card(
        "service", "② 服务与平台联调",
        "通用监听地址 + 2A / 2B 两种对接模式（可同时保留配置）",
        "card_step2", "card_step2_border",
    )
    tk.Label(
        service, text="通用监听（两种接入模式共用）",
        bg=service_bg, fg=theme.get("text_secondary", "#334155"),
        font=("Microsoft YaHei UI", 9, "bold"), anchor="w",
    ).pack(fill=tk.X, pady=(0, wt_dpi.scale(2)))
    _entry(service, "host", "监听地址", cfg.host or "0.0.0.0",
           hint="HTTP 服务监听地址（自动模式开启后拉起）。")
    _entry(service, "port", "监听端口", cfg.port or 8770)
    _entry(service, "public_base_url", "平台可达基址（可选）",
           cfg.public_base_url,
           hint="如 http://<执行机IP>:8770；留空按本机内网 IP 推导。")

    http_inner = _subcard(
        service, "http_url", "2A", "info",
        "HTTP URL 提交模式（/simple 与 /api/jobs）",
        "平台或联调工具直接把输入 zip URL 提交到本机服务；/simple 使用下面的 "
        "simple_key 鉴权，/api/jobs 使用自动生成的控制面 token；结果通过固定"
        "链接或签名 URL 下载。",
        theme.get("info", "#0284c7"),
    )
    _entry(
        http_inner, "simple_key", "简单联调 key（simple_key）",
        cfg.simple_key,
        hint="仅 2A 的 /simple 接口使用：平台 POST /simple/jobs?key=...，"
             "固定结果链接 /simple/result.zip?key=... 也用它；留空保存时会自动生成。")

    platform_inner = _subcard(
        service, "platform_openapi", "2B", "primary",
        "平台开放接口（FilePathId 下载 / 上传）",
        "平台通过 /platform/signal 触发任务；执行机用开放接口按 filePathId "
        "拉取项目输入，完成后上传 6 件成果并解析/保存机型。",
        theme.get("primary", "#2563eb"),
    )
    _entry(
        platform_inner, "platform_base_url", "平台 API 基址（BASE_URL）",
        cfg.platform_base_url,
        hint="仅 2B 使用：平台开放接口基址，如 http://<平台地址>；实际调用 "
             "{BASE_URL}/open/v1/...（文件清单/下载/上传/任务）。")
    _entry(
        platform_inner, "platform_api_key", "平台 X-API-Key",
        cfg.platform_api_key, secret=True,
        hint="平台开放接口鉴权密钥（请求头 X-API-Key）；只保存在本机配置。")
    _entry(
        platform_inner, "notify_token", "信号校验 X-Notify-Token（可选）",
        cfg.notify_token, secret=True,
        hint="平台 POST /platform/signal 携带；留空则不校验该请求头。")

    platform_bg = str(platform_inner.cget("bg"))
    tk.Frame(platform_inner, bg=border, height=1).pack(
        fill=tk.X, pady=(wt_dpi.scale(8), wt_dpi.scale(6)))
    tk.Label(
        platform_inner,
        text="平台输入前置获取（仅在自动模式「获取输入」阶段执行，不属于成果上传）",
        bg=platform_bg, fg=theme.get("text_secondary", "#334155"),
        font=("Microsoft YaHei UI", 9, "bold"), anchor="w", justify="left",
        wraplength=wt_dpi.scale(760),
    ).pack(fill=tk.X, pady=(0, wt_dpi.scale(2)))
    corrected_var = tk.BooleanVar(
        value=bool(cfg.platform_fetch_corrected))
    matrix_var = tk.BooleanVar(value=bool(cfg.platform_fetch_matrix))
    _checkbutton(
        platform_inner, "platform_fetch_corrected",
        "前置获取：提交平台 4.5 订正测风数据任务（取回订正序列 .tim 输入）",
        corrected_var, wrap=wt_dpi.scale(740))
    _checkbutton(
        platform_inner, "platform_fetch_matrix",
        "前置获取：提交平台 4.6 湍流矩阵任务（取回 TI / TISD 输入）",
        matrix_var, wrap=wt_dpi.scale(740))
    note_bg = theme.get("info_soft", "#e0f2fe")
    note = tk.Frame(platform_inner, bg=note_bg, padx=wt_dpi.scale(8),
                    pady=wt_dpi.scale(6))
    note.pack(fill=tk.X, pady=(wt_dpi.scale(6), 0))
    tk.Label(
        note,
        text="说明：上面两项只决定“获取输入”阶段是否调用平台 4.5 / 4.6 任务，"
             "把订正测风数据、湍流矩阵取回为本地计算用的中间输入；它们不是结果"
             "上传步骤，也不会额外上传文件。\n"
             "最终上传固定为 6 件交付物（filePathId 101–106）：综合1总表、"
             "综合1 IEC 总结、综合2 IEC 总结、综合3 IEC 总结、综合1风频矩阵、"
             "综合1湍流强度矩阵，不受这里勾选影响。",
        bg=note_bg, fg=theme.get("info_text", "#075985"),
        font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
        wraplength=wt_dpi.scale(740),
    ).pack(fill=tk.X)

    # ── ③ 执行策略 ────────────────────────────────────────────────────
    policy, policy_bg = _card(
        "policy", "③ 执行策略",
        "写库/试运行/Mapping 等待与计算作业参数",
        "card_step3", "card_step3_border",
    )
    opts = tk.Frame(policy, bg=policy_bg)
    opts.pack(fill=tk.X, pady=(wt_dpi.scale(2), wt_dpi.scale(2)))
    prod_var = tk.BooleanVar(value=bool(cfg.allow_production_write))
    dry_var = tk.BooleanVar(value=bool(cfg.dry_run_first))
    skip_var = tk.BooleanVar(value=bool(cfg.skip_mapping_wait))
    for key, label, var in (
            ("allow_production_write", "允许写入主库", prod_var),
            ("dry_run_first", "先 dry-run 再正式写库", dry_var),
            ("skip_mapping_wait", "跳过等待综合4 Mapping", skip_var)):
        _checkbutton(opts, key, label, var, pack_side=tk.LEFT)

    timeout_row = tk.Frame(policy, bg=policy_bg)
    timeout_row.pack(fill=tk.X, pady=(wt_dpi.scale(6), 0))
    tk.Label(
        timeout_row, text="CFD/综合等待上限（小时）",
        bg=policy_bg, fg=text, font=("Microsoft YaHei UI", 9, "bold"),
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
        timeout_row, text="作业优先级", bg=policy_bg, fg=text,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side=tk.LEFT)
    ttk.Combobox(
        timeout_row, textvariable=priority_var, width=12, state="readonly",
        values=("VERYLOW", "LOW", "MEDIUM", "HIGH", "CRITICAL"),
        font=("Microsoft YaHei UI", 9),
    ).pack(side=tk.LEFT, padx=(6, 0))

    setattr(app, "_auto_mode_settings_bool_vars", {
        "allow_production_write": prod_var,
        "dry_run_first": dry_var,
        "skip_mapping_wait": skip_var,
        "platform_fetch_corrected": corrected_var,
        "platform_fetch_matrix": matrix_var,
    })

    # ── 固定底部：状态 + 操作按钮 ────────────────────────────────────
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

    # 全部控件创建后再绑定滚轮，避免子控件拦截滚轮导致页面无法滚动。
    _bind_mousewheel(body)
    body.update_idletasks()
    _on_body_configure()
