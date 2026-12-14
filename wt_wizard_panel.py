# encoding: utf-8
"""「全链构建」向导页的界面构建器（P2：从 WT_Launcher.py 纯移动出来）。

为什么单独成文件
----------------
`WT_Launcher.py` 已经两万多行，向导页是其中最大的一块自包含 UI 构建逻辑。
这里只做**纯移动**：`build_wizard_panel` 的函数体逐行照搬，唯一的机械改动是
`self` → `app`，以及对只存在于 `WT_Launcher` 的四个符号（进度条控件类、
滚轮路由、摘要哨兵、滚动区调度器）改为由调用方以参数传入。控件顺序、
属性名、回调、事件绑定与测试可见行为全部保持原样；向导的业务逻辑
（`_wizard_*` 方法）仍留在 `LauncherApp` 上，本模块只负责搭架子。

调用关系
--------
`LauncherApp._build_wizard_panel(parent)` 是一层薄壳，转调本模块并注入上面
四个符号；外部（含单测与惰性构建 `_ensure_ui_mode_built`）继续按原来的方法名
调用，签名与返回值不变。
"""

import tkinter as tk
from tkinter import ttk

import wt_auto_mode
import wt_dpi
import wt_theme


_WIZARD_MORE_REPARSE_ENTRY = 0
_WIZARD_MORE_CLEAR_ENTRY = 1
_WIZARD_MORE_ADV_ENTRY = 3


def _attach_tooltip(widget, text: str) -> None:
    """为 Tk 控件绑定轻量悬浮提示（Enter 显示、Leave/Destroy 销毁）。"""
    tip_text = str(text or "").strip()
    if not tip_text:
        return
    state = {"win": None}

    def _hide(_event=None):
        win = state["win"]
        state["win"] = None
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _show(_event=None):
        _hide()
        try:
            win = tk.Toplevel(widget)
            win.wm_overrideredirect(True)
            win.attributes("-topmost", True)
            x = widget.winfo_rootx() + 12
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            win.wm_geometry(f"+{x}+{y}")
            lbl = tk.Label(
                win, text=tip_text, bg="#0f172a", fg="#f8fafc",
                font=("Microsoft YaHei UI", 9), padx=10, pady=6,
                justify="left", wraplength=wt_dpi.scale(420),
                relief=tk.SOLID, bd=1,
            )
            lbl.pack()
            state["win"] = win
        except Exception:  # noqa: BLE001
            _hide()

    widget.bind("<Enter>", _show, add="+")
    widget.bind("<Leave>", _hide, add="+")
    widget.bind("<ButtonPress>", _hide, add="+")
    widget.bind("<Destroy>", _hide, add="+")


def _tint_subtree(widget, tint, border, theme):
    """将卡片内部沿用通用白底/深边框的 Tk 控件统一染成当前步骤卡浅底。

    仅处理 tk.Frame/Label/Checkbutton/Button/Entry，跳过 Canvas/Text；
    语义色按钮（success/primary/danger）、panel_soft 体检卡与时间线、
    primary_soft 徽标、warning_soft 提示盒因底色不等于 theme["card"] 而天然保留。
    """
    if not tint:
        return
    card_bg = str(theme.get("card", "#ffffff")).lower()
    tint_bg = str(tint).lower()
    border_dark = str(theme.get("border_dark", "#cbd5e1")).lower()
    allowed = (tk.Frame, tk.Label, tk.Checkbutton, tk.Button, tk.Entry)
    stack = [widget]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (tk.Canvas, tk.Text)):
            continue
        if cur is not widget and isinstance(cur, tk.Frame):
            try:
                frame_bg = str(cur.cget("bg") or "").lower()
                if frame_bg and frame_bg not in (card_bg, tint_bg):
                    continue
            except tk.TclError:
                pass
        if isinstance(cur, allowed):
            for opt in ("bg", "activebackground", "selectcolor"):
                try:
                    val = str(cur.cget(opt) or "").lower()
                    if val == card_bg:
                        cur.config(**{opt: tint})
                except tk.TclError:
                    pass
            if border:
                try:
                    hb = str(cur.cget("highlightbackground") or "").lower()
                    if hb == border_dark:
                        cur.config(highlightbackground=border)
                except tk.TclError:
                    pass
        try:
            stack.extend(cur.winfo_children())
        except tk.TclError:
            pass


def wizard_card(app, parent, number, title, subtitle, tint=None, border=None):
    theme = app.theme
    bg_color = tint or theme["card"]
    border_color = border or theme.get("border_dark", "#cbd5e1")
    card = tk.Frame(
        parent, bg=bg_color, padx=16, pady=12,
        highlightthickness=1, highlightbackground=border_color,
    )
    card.pack(fill=tk.X, pady=(0, 10))
    head = tk.Frame(card, bg=bg_color)
    head.pack(fill=tk.X, anchor="w")
    tk.Label(
        head, text=str(number), font=("Microsoft YaHei UI", 11, "bold"),
        bg=theme["primary_soft"], fg=theme["primary_text"], padx=8, pady=2,
    ).pack(side=tk.LEFT, padx=(0, 8))
    tk.Label(
        head, text=title, font=("Microsoft YaHei UI", 13, "bold"),
        bg=bg_color, fg=theme["text"],
    ).pack(side=tk.LEFT)
    if subtitle:
        sub_lbl = tk.Label(
            head, text=subtitle, font=("Microsoft YaHei UI", 9),
            bg=bg_color, fg=theme["muted"],
        )
        sub_lbl.pack(side=tk.LEFT, padx=(10, 0))
        reg = getattr(app, "_ui_note_register", None)
        if callable(reg):
            reg(sub_lbl)
    body = tk.Frame(card, bg=bg_color)
    body.pack(fill=tk.X, anchor="w", pady=(8, 0))
    return card, body


def _layout_step1_action_row(preview_btn, action_sep, env_btn, cloudmap_btn, mode):
    """按宽/窄模式排布第 1 步主操作行，保持 1 主 + 2 次级层次与阅读顺序。"""
    pad8 = wt_dpi.scale(8)
    pad4 = wt_dpi.scale(4)
    if mode == "narrow":
        action_sep.grid_remove()
        preview_btn.grid(row=0, column=0, columnspan=2, sticky="nsw", padx=0, pady=(0, pad8))
        env_btn.grid(row=1, column=0, columnspan=1, sticky="nsw", padx=(0, pad8), pady=0)
        cloudmap_btn.grid(row=1, column=1, columnspan=1, sticky="nsw", padx=0, pady=0)
    else:
        preview_btn.grid(row=0, column=0, columnspan=1, sticky="nsw", padx=(0, pad8), pady=0)
        action_sep.grid(row=0, column=1, sticky="ns", padx=(0, pad8), pady=(pad4, pad4))
        env_btn.grid(row=0, column=2, columnspan=1, sticky="nsw", padx=(0, pad8), pady=0)
        cloudmap_btn.grid(row=0, column=3, columnspan=1, sticky="nsw", padx=0, pady=0)


def _bind_step1_responsive_layout(
    step1,
    workdir_label,
    mat_labels,
    preview_btn,
    action_sep,
    env_btn,
    cloudmap_btn,
    mat_padx,
    mat_col_gap,
):
    """为第 1 步卡片绑定 120ms 去抖的宽度自适应（换行宽度与窄窗两行切换）。"""
    state = {
        "after_id": None,
        "applied_width": None,
        "mode": "wide",
        "workdir_wrap": None,
        "mat_wrap": None,
    }

    def _apply():
        state["after_id"] = None
        try:
            if not step1.winfo_exists():
                return
            avail = int(step1.winfo_width() or 0)
        except tk.TclError:
            return
        if avail <= 1 or avail == state["applied_width"]:
            return
        state["applied_width"] = avail

        # 1. 工作目录标签随卡片可用宽度自动换行
        workdir_wrap = max(wt_dpi.scale(240), avail - wt_dpi.scale(8))
        if workdir_wrap != state["workdir_wrap"]:
            state["workdir_wrap"] = workdir_wrap
            try:
                workdir_label.config(wraplength=workdir_wrap)
            except tk.TclError:
                pass

        # 2. 材料体检卡 3 列等宽单元格随宽度换行，避免窄窗口截断
        #    以卡片自身宽度为准（标签 master 即体检卡），不再对卡片外边距做猜测
        try:
            card_w = int(mat_labels[0].master.winfo_width() or 0)
        except tk.TclError:
            card_w = 0
        mat_inner = (card_w if card_w > 1 else avail) - 2 * mat_padx - 2 * mat_col_gap
        col_wrap = max(wt_dpi.scale(80), mat_inner // 3)
        if col_wrap != state["mat_wrap"]:
            state["mat_wrap"] = col_wrap
            for lbl in mat_labels:
                try:
                    lbl.config(wraplength=col_wrap)
                except tk.TclError:
                    pass

        # 3. 主操作行在窄窗口下切换为两行（主操作独行，2 个查看入口成组在第二行），带滞回防抖动
        try:
            needed_wide = (
                int(preview_btn.winfo_reqwidth() or 0)
                + int(env_btn.winfo_reqwidth() or 0)
                + int(cloudmap_btn.winfo_reqwidth() or 0)
                + wt_dpi.scale(28)
            )
        except tk.TclError:
            return
        hyst = wt_dpi.scale(24)
        cur_mode = state["mode"]
        new_mode = cur_mode
        if cur_mode == "wide" and avail < needed_wide:
            new_mode = "narrow"
        elif cur_mode == "narrow" and avail >= needed_wide + hyst:
            new_mode = "wide"
        if new_mode != cur_mode:
            state["mode"] = new_mode
            try:
                _layout_step1_action_row(
                    preview_btn, action_sep, env_btn, cloudmap_btn, new_mode
                )
            except tk.TclError:
                pass

    def _on_configure(event):
        new_w = int(getattr(event, "width", 0) or 0)
        if new_w <= 1 or new_w == state["applied_width"]:
            return
        old_id = state["after_id"]
        if old_id is not None:
            try:
                step1.after_cancel(old_id)
            except tk.TclError:
                pass
        try:
            state["after_id"] = step1.after(120, _apply)
        except tk.TclError:
            state["after_id"] = None

    def _on_destroy(_event=None):
        old_id = state["after_id"]
        state["after_id"] = None
        if old_id is not None:
            try:
                step1.after_cancel(old_id)
            except tk.TclError:
                pass

    step1.bind("<Configure>", _on_configure, add="+")
    step1.bind("<Destroy>", _on_destroy, add="+")


def wizard_adv_entry(app, parent, row, label, variable, browse=False):
    theme = app.theme
    tk.Label(parent, text=label, bg=theme["card"], fg=theme["text"],
             font=("Microsoft YaHei UI", 9, "bold"), anchor="w").grid(
        row=row, column=0, sticky="w", padx=(0, 8), pady=3)
    entry = tk.Entry(parent, textvariable=variable, font=("Microsoft YaHei UI", 10),
                     bg=theme["card"], fg=theme["text"], relief=tk.FLAT,
                     highlightthickness=1, highlightbackground=theme["border"])
    entry.grid(row=row, column=1, sticky="ew", pady=3, ipady=2)
    if browse:
        tk.Button(parent, text="浏览…", command=lambda v=variable: app._wizard_pick_dir(v),
                  bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
                  padx=8, pady=2, cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).grid(
            row=row, column=2, padx=(6, 0))


class AutoModeSwitch(tk.Canvas):
    """手动 / 自动滑动开关（圆角轨道 + 滑动滑块 + 平滑动画）。

    点击或键盘空格/回车切换；状态由 LauncherApp._auto_mode_paint_toggle
    通过 ``set_enabled`` 同步。保留 ``auto_mode_var`` 作为逻辑状态来源。
    """

    def __init__(self, parent, app, **kwargs):
        self.app = app
        self.theme = getattr(app, "theme", {}) or {}
        self._enabled = bool(getattr(app, "auto_mode_enabled", False))
        self._pos = 1.0 if self._enabled else 0.0
        self._anim_id = None
        self._width_px = wt_dpi.scale(132)
        self._height_px = wt_dpi.scale(30)
        bg = self.theme.get("bg", "#f8fafc")
        super().__init__(
            parent, width=self._width_px, height=self._height_px, bg=bg,
            highlightthickness=0, bd=0, relief=tk.FLAT, cursor="hand2",
            takefocus=1)
        self.bind("<Button-1>", self._on_toggle)
        self.bind("<space>", self._on_toggle)
        self.bind("<Return>", self._on_toggle)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._redraw()

    def enabled(self) -> bool:
        return bool(self._enabled)

    def _on_destroy(self, _event=None):
        self._cancel_animation()

    def _on_toggle(self, _event=None):
        handler = getattr(self.app, "_auto_mode_switch", None)
        if callable(handler):
            handler(not bool(getattr(self.app, "auto_mode_enabled", False)))
        return "break"

    def _cancel_animation(self):
        if self._anim_id is not None:
            try:
                self.after_cancel(self._anim_id)
            except Exception:  # noqa: BLE001
                pass
            self._anim_id = None

    def set_enabled(self, enabled, animate=True):
        enabled = bool(enabled)
        target = 1.0 if enabled else 0.0
        if enabled == self._enabled and abs(self._pos - target) < 1e-3:
            self._redraw()
            return
        self._enabled = enabled
        self._cancel_animation()
        if not animate or abs(self._pos - target) < 1e-3:
            self._pos = target
            self._redraw()
            return
        start = self._pos
        steps = 8

        def _step(index=1):
            self._anim_id = None
            progress = float(index) / float(steps)
            eased = 1.0 - (1.0 - progress) ** 3
            self._pos = start + (target - start) * eased
            try:
                self._redraw()
            except tk.TclError:
                return
            if index < steps:
                try:
                    self._anim_id = self.after(16, lambda: _step(index + 1))
                except tk.TclError:
                    self._anim_id = None

        try:
            self._anim_id = self.after(16, _step)
        except tk.TclError:
            self._pos = target
            self._redraw()

    def _round_shape(self, x1, y1, x2, y2, color, tag):
        radius = max(1.0, (y2 - y1) / 2.0)
        self.create_oval(x1, y1, x1 + 2 * radius, y2, fill=color,
                         outline=color, tags=tag)
        self.create_oval(x2 - 2 * radius, y1, x2, y2, fill=color,
                         outline=color, tags=tag)
        self.create_rectangle(x1 + radius, y1, x2 - radius, y2, fill=color,
                              outline=color, tags=tag)

    def _redraw(self):
        self.delete("all")
        width = max(80, int(self._width_px))
        height = max(22, int(self._height_px))
        pad = wt_dpi.scale(3)
        knob_width = wt_dpi.scale(58)
        theme = self.theme
        enabled = bool(self._enabled)
        track_color = (theme.get("primary", "#2563eb") if enabled
                       else theme.get("secondary_active", "#e2e8f0"))
        knob_x = pad + max(0.0, (width - 2 * pad - knob_width) * self._pos)
        knob_y1 = pad
        knob_y2 = height - pad
        self._round_shape(0, 0, width, height, track_color, "track")
        edge = theme.get("border_dark", "#cbd5e1") if not enabled \
            else theme.get("primary_hover", "#1d4ed8")
        self._round_shape(knob_x, knob_y1, knob_x + knob_width, knob_y2,
                          edge, "knob_edge")
        self._round_shape(knob_x + 1, knob_y1 + 1,
                          knob_x + knob_width - 1, knob_y2 - 1,
                          "#ffffff", "knob")
        center_y = height / 2.0
        knob_mid = knob_x + knob_width / 2.0
        knob_on_left = knob_mid < width / 2.0
        if enabled:
            inside_color = theme.get("primary", "#2563eb")
            outside_color = "#dbeafe"
        else:
            inside_color = theme.get("text", "#0f172a")
            outside_color = theme.get("text_secondary", "#334155")
        font = ("Microsoft YaHei UI", 9, "bold")
        self.create_text(
            width / 4.0, center_y, text="手动",
            fill=inside_color if knob_on_left else outside_color, font=font)
        self.create_text(
            width * 3.0 / 4.0, center_y, text="自动",
            fill=outside_color if knob_on_left else inside_color, font=font)


def build_wizard_panel(app, parent, progress_bar, wheel_router,
                       summary_unset, scrollregion_scheduler):
    """全链构建页：三步向导 + 进度行 + 人话结果。

    内容比窗口高时用 Canvas 纵向滚动（与“分步执行”页同一套滚轮路由），
    这样 125% DPI / 小窗口下不会把“开始”按钮裁到屏幕外。
    """
    theme = app.theme
    canvas = tk.Canvas(parent, bg=theme["bg"], highlightthickness=0)
    vbar = wt_theme.create_modern_scrollbar(parent, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    inner = tk.Frame(canvas, bg=theme["bg"], padx=18, pady=14)
    window_id = canvas.create_window((0, 0), window=inner, anchor="nw", tags="wizard_inner")

    def _on_canvas_configure(event):
        try:
            canvas.itemconfigure(window_id, width=max(1, event.width))
        except Exception:
            pass

    inner.bind("<Configure>", scrollregion_scheduler(canvas))
    canvas.bind("<Configure>", _on_canvas_configure)
    canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    vbar.pack(side=tk.RIGHT, fill=tk.Y)
    try:
        wheel_router.register(canvas)
        wheel_router.bind_root(app.root)
    except Exception:  # noqa: BLE001 —— 滚轮路由失败不阻断页面
        pass
    app._wizard_canvas = canvas
    app._wizard_inner = inner
    outer = inner

    # 顶部标题 + 连接配置入口
    top = tk.Frame(outer, bg=theme["bg"])
    top.pack(fill=tk.X, pady=(0, 10))
    left = tk.Frame(top, bg=theme["bg"])
    left.pack(side=tk.LEFT, fill=tk.X, expand=True)
    title_row = tk.Frame(left, bg=theme["bg"])
    title_row.pack(anchor="w")
    tk.Label(
        title_row, text="🚀 项目构建", font=("Microsoft YaHei UI", 19, "bold"),
        bg=theme["bg"], fg=theme["text"],
    ).pack(side=tk.LEFT)
    # 手动/自动滑动开关：自动模式由平台 POST 触发，服务随开关启动/停止。
    if not hasattr(app, "auto_mode_var"):
        app.auto_mode_var = tk.BooleanVar(
            value=bool(getattr(app, "auto_mode_enabled", False)))
    _auto_toggle = tk.Frame(
        title_row, bg=theme["bg"], padx=wt_dpi.scale(6), pady=0)
    _auto_toggle.pack(side=tk.LEFT, padx=(wt_dpi.scale(14), 0))
    app.auto_mode_switch = AutoModeSwitch(_auto_toggle, app)
    app.auto_mode_switch.pack(side=tk.LEFT, pady=wt_dpi.scale(2))
    if not hasattr(app, "auto_mode_status_var"):
        app.auto_mode_status_var = tk.StringVar(value="手动模式：使用下方向导构建。")
    app.auto_mode_status_row = tk.Frame(left, bg=theme["bg"])
    app.auto_mode_status_row.pack(anchor="w", pady=(wt_dpi.scale(4), 0))
    app.auto_mode_status_label = tk.Label(
        app.auto_mode_status_row, textvariable=app.auto_mode_status_var, bg=theme["bg"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left", wraplength=wt_dpi.scale(700),
    )
    app.auto_mode_status_label.pack(side=tk.LEFT, anchor="w")
    app.btn_auto_resume = tk.Button(
        app.auto_mode_status_row, text="↻ 继续此任务",
        command=app._auto_mode_resume,
        bg=theme.get("warning", "#d97706"), fg="#ffffff", relief=tk.FLAT,
        padx=wt_dpi.scale(10), pady=wt_dpi.scale(2), cursor="hand2",
        font=("Microsoft YaHei UI", 8, "bold"),
        activebackground=theme.get("warning_hover", "#b45309"),
        activeforeground="#ffffff",
    )
    # 仅 blocked 时由 _auto_mode_update_status 显示，平时不占位。
    app._auto_mode_paint_toggle()
    right = tk.Frame(top, bg=theme["bg"])
    right.pack(side=tk.RIGHT)
    if not hasattr(app, "mup_profile_var"):
        app.mup_profile_var = tk.StringVar(value="")
    app.wizard_profile_label = tk.Label(
        right, textvariable=app.mup_profile_var, bg=theme["bg"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="e",
    )
    app.wizard_profile_label.pack(side=tk.RIGHT, padx=(8, 0))
    app.btn_wizard_profile = tk.Button(
        right, text="🔌 连接配置", command=app.open_mup_profile_dialog,
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
        padx=12, pady=5, cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
        activebackground=theme["secondary_active"],
    )
    app.btn_wizard_profile.pack(side=tk.RIGHT)

    # 以下三步向导/进度/结果都放进独立容器，自动模式时整块遮罩锁定。
    wizard_body = tk.Frame(outer, bg=theme["bg"])
    wizard_body.pack(fill=tk.BOTH, expand=True)
    outer = wizard_body
    app._wizard_manual_frame = wizard_body

    # ── 1. 项目文件夹 ──
    app._wizard_step1_card, step1 = wizard_card(
        app, outer, "1", "选择项目文件夹", "",
        tint=theme.get("card_step1"), border=theme.get("card_step1_border"),
    )
    row1 = tk.Frame(step1, bg=theme["card"])
    row1.pack(fill=tk.X)
    app.btn_wizard_workdir = tk.Button(
        row1, text="📁 选择项目文件夹…", command=app._wizard_pick_work_dir,
        bg=theme["primary"], fg="#ffffff", relief=tk.FLAT,
        padx=wt_dpi.scale(16), pady=wt_dpi.scale(6),
        cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
        activebackground=theme["primary_hover"], activeforeground="#ffffff",
    )
    app.btn_wizard_workdir.pack(side=tk.LEFT)
    app.btn_wizard_more = tk.Button(
        row1, text="⋯ 更多", command=app._wizard_open_more_menu,
        bg=theme["secondary"], fg=theme["text_secondary"], relief=tk.FLAT,
        padx=wt_dpi.scale(10), pady=wt_dpi.scale(3), cursor="hand2",
        font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"], activeforeground=theme["text"],
    )
    app.btn_wizard_more.pack(side=tk.LEFT, padx=(wt_dpi.scale(8), 0))
    app.wizard_more_menu = tk.Menu(app.btn_wizard_more, tearoff=0)
    app.wizard_more_menu.add_command(
        label="🔄 重新读取解析", command=lambda: app._wizard_reparse_project())
    app.wizard_more_menu.add_command(
        label="🗑 清除项目选择", command=lambda: app._wizard_clear_project_selection())
    app.wizard_more_menu.add_separator()
    app.wizard_more_menu.add_command(
        label="⚙ 高级选项（站点名 / 输出目录）",
        command=lambda: app._wizard_toggle_advanced())
    assert app.wizard_more_menu.index(tk.END) == _WIZARD_MORE_ADV_ENTRY

    app.wizard_workdir_var = tk.StringVar(value="")
    app.wizard_workdir_label = tk.Label(
        step1, textvariable=app.wizard_workdir_var, bg=theme["card"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
        justify="left", wraplength=wt_dpi.scale(680),
    )
    app.wizard_workdir_label.pack(fill=tk.X, pady=(wt_dpi.scale(2), 0))

    # 高级选项（站点名/输出目录）：由「⋯ 更多」菜单控制显示/收起，默认不占版面
    app._wizard_adv_visible = False
    app.wizard_advanced_frame = tk.Frame(
        step1, bg=theme["card"], padx=wt_dpi.scale(12), pady=wt_dpi.scale(8),
        highlightthickness=1, highlightbackground=theme["border"],
    )
    app.wizard_advanced_frame.columnconfigure(1, weight=1)
    app.wizard_site_var = tk.StringVar(value="")
    app.wizard_out_var = tk.StringVar(value="")
    wizard_adv_entry(app, app.wizard_advanced_frame, 0, "站点名覆盖（可空）", app.wizard_site_var)
    wizard_adv_entry(app, app.wizard_advanced_frame, 1, "输出目录（可空）", app.wizard_out_var, browse=True)

    # 材料就绪体检卡 (wizard_mat_card: 3 列 × 2 行等宽网格 + 行间细分隔线)
    _mat_padx = wt_dpi.scale(16)
    _mat_pady = wt_dpi.scale(12)
    _mat_col_gap = wt_dpi.scale(16)
    _mat_row_gap = wt_dpi.scale(8)
    app.wizard_mat_card = tk.Frame(
        step1, bg=theme["panel_soft"], padx=_mat_padx, pady=_mat_pady,
        highlightthickness=1, highlightbackground=theme["border"],
    )
    app.wizard_mat_card.pack(fill=tk.X, pady=(wt_dpi.scale(12), 0))
    for col_idx in (0, 2, 4):
        app.wizard_mat_card.columnconfigure(col_idx, weight=1, uniform="mat_col")
    for spacer_col in (1, 3):
        app.wizard_mat_card.columnconfigure(spacer_col, weight=0, minsize=_mat_col_gap)

    app.wizard_mat_site_var = tk.StringVar(value="○ 站点工程: 未识别")
    app.wizard_mat_terrain_var = tk.StringVar(value="○ 地形 DEM: 未识别")
    app.wizard_mat_turbines_var = tk.StringVar(value="○ 机组排布: 未识别")
    app.wizard_mat_masts_var = tk.StringVar(value="○ 测风塔: 未识别")
    app.wizard_mat_domain_var = tk.StringVar(value="○ 中心半径: 待解析")
    app.wizard_mat_coverage_var = tk.StringVar(value="○ 计算域覆盖: 在“项目参数设置”里查看")

    _mat_font = ("Microsoft YaHei UI", 10, "bold")
    _mat_init_wrap = wt_dpi.scale(200)
    # Row 0 of mat card: 站点工程, 地形 DEM, 机组排布
    app.wizard_mat_site_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_site_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_site_label.grid(
        row=0, column=0, sticky="nsew", padx=0, pady=(0, _mat_row_gap))
    app.wizard_mat_terrain_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_terrain_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_terrain_label.grid(
        row=0, column=2, sticky="nsew", padx=0, pady=(0, _mat_row_gap))
    app.wizard_mat_turbines_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_turbines_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_turbines_label.grid(
        row=0, column=4, sticky="nsew", padx=0, pady=(0, _mat_row_gap))

    # 行间细分隔线，仅使用主题既有 border 键
    tk.Frame(
        app.wizard_mat_card, height=1, bg=theme["border"],
    ).grid(row=1, column=0, columnspan=5, sticky="ew", pady=(0, _mat_row_gap))

    # Row 2 of mat card: 测风塔, 中心半径, 计算域覆盖
    app.wizard_mat_masts_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_masts_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_masts_label.grid(
        row=2, column=0, sticky="nsew", padx=0, pady=0)
    app.wizard_mat_domain_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_domain_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_domain_label.grid(
        row=2, column=2, sticky="nsew", padx=0, pady=0)
    app.wizard_mat_coverage_label = tk.Label(
        app.wizard_mat_card, textvariable=app.wizard_mat_coverage_var,
        bg=theme["panel_soft"], fg=theme["text"], font=_mat_font,
        anchor="nw", justify="left", wraplength=_mat_init_wrap,
    )
    app.wizard_mat_coverage_label.grid(
        row=2, column=4, sticky="nsew", padx=0, pady=0)

    # 主操作行（1 主入口 + 2 次级查看入口成组；窄窗口自适应两行，保持阅读顺序）
    app.wizard_action_row = tk.Frame(step1, bg=theme["card"])
    app.wizard_action_row.pack(fill=tk.X, pady=(wt_dpi.scale(12), 0))
    app.btn_wizard_preview = tk.Button(
        app.wizard_action_row, text="🔎 项目参数设置",
        command=app._wizard_open_project_preview,
        bg=theme["primary"], fg="#ffffff", relief=tk.FLAT,
        padx=wt_dpi.scale(16), pady=wt_dpi.scale(6), cursor="hand2",
        font=("Microsoft YaHei UI", 10, "bold"),
        activebackground=theme["primary_hover"], activeforeground="#ffffff",
        state=tk.DISABLED,
    )
    _attach_tooltip(
        app.btn_wizard_preview,
        "查看输入材料、计算核数、分幅扫描/挂载与本地 tif 添加。",
    )
    _action_sep = tk.Frame(
        app.wizard_action_row, width=1, bg=theme["border_dark"],
    )
    app.btn_wizard_env = tk.Button(
        app.wizard_action_row, text="🗺️ 查看地形/粗糙度覆盖",
        command=lambda: app._wizard_open_project_preview(open_map=True),
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
        padx=wt_dpi.scale(12), pady=wt_dpi.scale(6), cursor="hand2",
        font=("Microsoft YaHei UI", 10),
        activebackground=theme["secondary_active"], activeforeground=theme["text"],
        state=tk.DISABLED,
    )
    app.btn_wizard_cloudmap = tk.Button(
        app.wizard_action_row, text="🌤️ 云图查看/编辑",
        command=app._wizard_open_cloudmap_viewer,
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT,
        padx=wt_dpi.scale(12), pady=wt_dpi.scale(6), cursor="hand2",
        font=("Microsoft YaHei UI", 10),
        activebackground=theme["secondary_active"], activeforeground=theme["text"],
        state=tk.DISABLED,
    )
    _attach_tooltip(
        app.btn_wizard_cloudmap,
        "打开综合结果的云图查看/编辑器：选择 Surfer .dat 后可切字段、调色标、\n"
        "编辑风机/测风塔点位并导出 PNG；项目目录会自动带入。",
    )
    _layout_step1_action_row(
        app.btn_wizard_preview,
        _action_sep,
        app.btn_wizard_env,
        app.btn_wizard_cloudmap,
        "wide",
    )
    _bind_step1_responsive_layout(
        step1,
        app.wizard_workdir_label,
        (
            app.wizard_mat_site_label,
            app.wizard_mat_terrain_label,
            app.wizard_mat_turbines_label,
            app.wizard_mat_masts_label,
            app.wizard_mat_domain_label,
            app.wizard_mat_coverage_label,
        ),
        app.btn_wizard_preview,
        _action_sep,
        app.btn_wizard_env,
        app.btn_wizard_cloudmap,
        _mat_padx,
        _mat_col_gap,
    )

    # 保留变量与隐藏控件以兼容既有状态刷新与测试，不再在界面上重复占行展示
    app.wizard_project_summary_var = tk.StringVar(value="尚未选择项目文件夹。")
    app.wizard_project_summary_label = tk.Label(
        step1, textvariable=app.wizard_project_summary_var, bg=theme["panel_soft"],
        fg=theme["text_secondary"], font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left",
    )

    # ── 2. 目标库 / 目标 vault ──
    reg = getattr(app, "_ui_note_register", None)
    app._wizard_step2_card, step2 = wizard_card(
        app, outer, "2", "确认目标库",
        "目标库与目标 vault 成对使用；写生产库前需输入库名确认。",
        tint=theme.get("card_step2"), border=theme.get("card_step2_border"),
    )
    row2 = tk.Frame(step2, bg=theme["card"])
    row2.pack(fill=tk.X)
    tk.Label(
        row2, text="目标库：", bg=theme["card"], fg=theme["text"],
        font=("Microsoft YaHei UI", 10, "bold"),
    ).pack(side=tk.LEFT)
    shared_db_var = getattr(app, "target_db_var", None)
    if shared_db_var is not None:
        app.wizard_db_var = shared_db_var
    elif not hasattr(app, "wizard_db_var") or app.wizard_db_var is None:
        # 无全局 canonical（如测试桩/独立构建）时退回 W62 的默认库口径
        default_db = ""
        getter = getattr(app, "_wizard_default_db", None)
        if callable(getter):
            try:
                default_db = str(getter(getattr(app, "project_work_dir", "")) or "").strip()
            except Exception:  # noqa: BLE001
                default_db = ""
        app.wizard_db_var = tk.StringVar(value=default_db or "MUPDB")
    if getattr(app, "_wizard_db_traced_var", None) is not app.wizard_db_var:
        app.wizard_db_var.trace_add("write", app._wizard_db_text_changed)
        app._wizard_db_traced_var = app.wizard_db_var
    app.wizard_db_combo = ttk.Combobox(
        row2, textvariable=app.wizard_db_var, width=42,
        font=("Microsoft YaHei UI", 10),
    )
    app.wizard_db_combo.pack(side=tk.LEFT, padx=(4, 6))
    _attach_tooltip(
        app.wizard_db_combo,
        "副本库（如 *_verify / *_test / *_sandbox）不存在时会自动建含现有数据的副本；\n"
        "主库在下拉中置顶；写入主库需勾选下方『允许写入主库』并逐字输入库名确认。",
    )
    app.btn_wizard_check_db = tk.Button(
        row2, text="检查", command=app._wizard_check_db,
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=4,
        cursor="hand2", font=("Microsoft YaHei UI", 10),
        activebackground=theme["secondary_active"],
    )
    app.btn_wizard_check_db.pack(side=tk.LEFT, padx=(0, 4))
    app.btn_wizard_refresh_db = tk.Button(
        row2, text="刷新列表",
        command=lambda: app._wizard_refresh_db_list_async(force=True),
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=10, pady=4,
        cursor="hand2", font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"],
    )
    app.btn_wizard_refresh_db.pack(side=tk.LEFT)
    app.wizard_db_hint_var = tk.StringVar(value="候选加载中…")
    app.wizard_db_hint_label = tk.Label(
        step2, textvariable=app.wizard_db_hint_var, bg=theme["card"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
        justify="left", wraplength=wt_dpi.scale(980),
    )
    app.wizard_db_hint_label.pack(fill=tk.X, pady=(5, 0))
    if callable(reg):
        reg(app.wizard_db_hint_label)

    row2b = tk.Frame(step2, bg=theme["card"])
    row2b.pack(fill=tk.X, pady=(7, 0))
    tk.Label(
        row2b, text="目标 vault：", bg=theme["card"], fg=theme["text"],
        font=("Microsoft YaHei UI", 10, "bold"),
    ).pack(side=tk.LEFT)
    shared_vault_var = getattr(app, "target_vault_var", None)
    if shared_vault_var is not None:
        app.wizard_vault_var = shared_vault_var
    elif not hasattr(app, "wizard_vault_var") or app.wizard_vault_var is None:
        app.wizard_vault_var = tk.StringVar(value="")
    if getattr(app, "_wizard_vault_traced_var", None) is not app.wizard_vault_var:
        app.wizard_vault_var.trace_add("write", app._wizard_vault_text_changed)
        app._wizard_vault_traced_var = app.wizard_vault_var
    app.wizard_vault_combo = ttk.Combobox(
        row2b, textvariable=app.wizard_vault_var, width=58,
        font=("Microsoft YaHei UI", 10),
    )
    app.wizard_vault_combo.pack(side=tk.LEFT, padx=(4, 6))
    _attach_tooltip(
        app.wizard_vault_combo,
        "目标 vault 与目标库配对：主库需对应生产 vault（内网 ftp://… 或本地路径），\n"
        "副本库留空即自动使用产物目录下的本地副本 vault。",
    )
    app.btn_wizard_pick_vault = tk.Button(
        row2b, text="浏览…",
        command=lambda: app._wizard_pick_dir(app.wizard_vault_var),
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=10, pady=4,
        cursor="hand2", font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"],
    )
    app.btn_wizard_pick_vault.pack(side=tk.LEFT)
    app.wizard_vault_hint_var = tk.StringVar(value="")
    app.wizard_vault_hint_label = tk.Label(
        step2, textvariable=app.wizard_vault_hint_var, bg=theme["card"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 9), anchor="w",
        justify="left", wraplength=wt_dpi.scale(980),
    )
    app.wizard_vault_hint_label.pack(fill=tk.X, pady=(4, 0))
    if callable(reg):
        reg(app.wizard_vault_hint_label)
    app.wizard_prod_var = tk.BooleanVar(value=True)
    app.wizard_prod_check = tk.Checkbutton(
        step2, text="允许写入主库（写入前需输入库名确认）",
        variable=app.wizard_prod_var, command=app._wizard_db_text_changed,
        bg=theme["card"], fg=theme["warning_text"], selectcolor=theme["card"],
        activebackground=theme["card"], activeforeground=theme["warning_text"],
        font=("Microsoft YaHei UI", 10), cursor="hand2",
    )
    app.wizard_prod_check.pack(anchor="w", pady=(7, 0))
    _attach_tooltip(
        app.wizard_prod_check,
        "同会话对同一主库授权后不再重复弹窗；失败回滚只撤销本次写入的数据。",
    )

    # 生产主库受控提示盒（_wizard_db_is_prod 为真时显示，降级为 info/warning_soft 提示）
    app.wizard_prod_warning_box = tk.Frame(
        step2, bg=theme.get("warning_soft", "#fef3c7"),
        padx=10, pady=6, highlightthickness=1,
        highlightbackground=theme.get("warning", "#d97706"),
    )
    tk.Label(
        app.wizard_prod_warning_box,
        text="ℹ 生产主库：本次写入前需输入库名确认；失败只回滚本次写入，不影响已有对象。",
        bg=theme.get("warning_soft", "#fef3c7"),
        fg=theme.get("warning_text", "#92400e"),
        font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left", wraplength=wt_dpi.scale(980),
    ).pack(fill=tk.X)

    # 生产主库会话级临时授权条（A4：命中会话授权时显示）
    app.wizard_prod_grant_bar = tk.Frame(
        step2, bg=theme.get("warning_soft", "#fffbeb"),
        padx=10, pady=5, highlightthickness=1,
        highlightbackground=theme.get("warning", "#f59e0b"),
    )
    app.wizard_prod_grant_label = tk.Label(
        app.wizard_prod_grant_bar,
        text="⚠ 生产主库写入授权：当前会话已获临时授权，本次构建将直接写入生产主库。",
        bg=theme.get("warning_soft", "#fffbeb"),
        fg=theme.get("warning_text", "#92400e"),
        font=("Microsoft YaHei UI", 9, "bold"),
        anchor="w", justify="left",
    )
    app.wizard_prod_grant_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
    app.btn_wizard_revoke_grant = tk.Button(
        app.wizard_prod_grant_bar,
        text="✕ 撤销授权",
        command=app._wizard_revoke_prod_grant,
        bg=theme.get("warning_soft", "#fef3c7"),
        fg=theme["text"],
        relief=tk.FLAT,
        padx=8,
        pady=2,
        cursor="hand2",
        font=("Microsoft YaHei UI", 9),
        activebackground=theme.get("warning_soft", "#fef3c7"),
    )
    app.btn_wizard_revoke_grant.pack(side=tk.RIGHT)

    app.wizard_db_status_var = tk.StringVar(value="尚未检查。")
    app.wizard_db_status_label = tk.Label(
        step2, textvariable=app.wizard_db_status_var, bg=theme["card"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 10), anchor="w",
        justify="left", wraplength=wt_dpi.scale(980),
    )
    app.wizard_db_status_label.pack(fill=tk.X, pady=(7, 0))

    # ── 3. 运行 ──
    app._wizard_step3_card, step3 = wizard_card(
        app, outer, "3", "执行项目构建", "",
        tint=theme.get("card_step3"), border=theme.get("card_step3_border"),
    )

    # 运行选项分组：2 列整齐网格，窄屏/高 DPI 不再横向裁切
    options_grid = tk.Frame(step3, bg=theme["card"])
    options_grid.pack(fill=tk.X)
    options_grid.columnconfigure(0, weight=1)
    options_grid.columnconfigure(1, weight=1)
    app.wizard_dry_run_var = tk.BooleanVar(value=True)
    app.wizard_vault_preflight_var = tk.BooleanVar(value=True)
    app.wizard_skip_synthesis_var = tk.BooleanVar(value=False)
    app.wizard_send_cfd_var = tk.BooleanVar(value=True)
    app.wizard_send_synthesis_var = tk.BooleanVar(value=True)
    app.wizard_skip_mapping_wait_var = tk.BooleanVar(value=True)
    _run_option_boxes = {}
    _grid_opts = (
        ("dry", 0, 0, app.wizard_dry_run_var,
         "试运行（dry-run，不写库）",
         "仅校验工作簿与参数，不写入数据库和 vault。"),
        ("cfd", 0, 1, app.wizard_send_cfd_var,
         "发送 CFD 计算并等待结果",
         "建完 CFD 对象后自动派发集群并等待结果落库（写入综合前）；已有结果自动跳过。"),
        ("pre", 1, 0, app.wizard_vault_preflight_var,
         "运行前全面预检（同名检查）",
         "写入前检查目标库同名记录、机型、元素配置与 vault 既有文件。"),
        ("syn", 1, 1, app.wizard_send_synthesis_var,
         "发送综合计算并等待结果",
         "建完综合对象后自动派发集群并等待结果落库（导出前）；已有结果自动跳过。"),
        ("skip_syn", 2, 0, app.wizard_skip_synthesis_var,
         "跳过综合分析（只建 CFD）",
         "仅创建站点与 CFD，之后再单独补建综合。"),
        ("mapping", 2, 1, app.wizard_skip_mapping_wait_var,
         "跳过等待综合4 Mapping",
         "综合 1–3（Nomapping）算完即继续导出，综合 4 在后台继续计算。"),
    )
    for _key, _r, _c, _var, _text, _tip in _grid_opts:
        _box = tk.Checkbutton(
            options_grid, text=_text, variable=_var,
            bg=theme["card"], fg=theme["text"], selectcolor=theme["card"],
            activebackground=theme["card"], activeforeground=theme["text"],
            font=("Microsoft YaHei UI", 10), cursor="hand2", anchor="w",
        )
        _box.grid(row=_r, column=_c, sticky="w", padx=(0, 14), pady=2)
        _attach_tooltip(_box, _tip)
        _run_option_boxes[_key] = _box
    app.wizard_cb_send_synthesis = _run_option_boxes["syn"]
    app.wizard_cb_skip_mapping_wait = _run_option_boxes["mapping"]

    # 计算作业优先级（2026-12-08）：发送 CFD/综合时交给 MUP 的 TaskPriority。
    # 以前宿主把枚举写死成 0（VERYLOW），自动化派发的作业永远排最低；现在可选，
    # 选择随 launcher_state.json 的 sendPriority 记到下次启动。
    _priority_choices = getattr(app, "wizard_send_priority_choices", ()) or (
        ("最低（VERYLOW）", "VERYLOW"),
        ("低（LOW）", "LOW"),
        ("中（MEDIUM，默认）", "MEDIUM"),
        ("高（HIGH）", "HIGH"),
        ("最高（CRITICAL）", "CRITICAL"),
    )
    if not hasattr(app, "wizard_send_priority_var"):
        app.wizard_send_priority_var = tk.StringVar(value=_priority_choices[2][0])
    _priority_row = tk.Frame(options_grid, bg=theme["card"])
    _priority_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 2))
    tk.Label(
        _priority_row, text="计算作业优先级：",
        bg=theme["card"], fg=theme["text"],
        font=("Microsoft YaHei UI", 10), anchor="w",
    ).pack(side=tk.LEFT)
    app.wizard_send_priority_combo = ttk.Combobox(
        _priority_row, textvariable=app.wizard_send_priority_var,
        values=[label for label, _value in _priority_choices],
        state="readonly", width=22, font=("Microsoft YaHei UI", 9),
    )
    app.wizard_send_priority_combo.pack(side=tk.LEFT, padx=(4, 10))
    priority_note = tk.Label(
        _priority_row,
        text="决定集群排队档：VERYLOW 最低 → CRITICAL 最高；缺省 MEDIUM"
             "（MUP 常规级）。",
        bg=theme["card"], fg=theme["muted"],
        font=("Microsoft YaHei UI", 9), anchor="w",
    )
    priority_note.pack(side=tk.LEFT)
    reg = getattr(app, "_ui_note_register", None)
    if callable(reg):
        reg(priority_note)

    def _priority_changed(*_args):
        save = getattr(app, "_schedule_launcher_state_save", None)
        if callable(save):
            save()

    app.wizard_send_priority_var.trace_add("write", _priority_changed)

    # 条件提示条（默认隐藏；未试运行通过且取消勾选「试运行」时显示）
    app.wizard_health_bar = tk.Frame(
        step3, bg=theme.get("warning_soft", "#fef3c7"),
        padx=10, pady=6, highlightthickness=1,
        highlightbackground=theme.get("warning", "#d97706"),
    )
    tk.Label(
        app.wizard_health_bar,
        text="⚠ 本项目尚未试运行通过：本次将直接写入目标库。建议先勾选「试运行」。",
        bg=theme.get("warning_soft", "#fef3c7"),
        fg=theme.get("warning_text", "#92400e"),
        font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left", wraplength=wt_dpi.scale(980),
    ).pack(fill=tk.X)

    def _on_run_hint_change(*_args):
        sync_fn = getattr(app, "_wizard_sync_run_hint", None)
        if callable(sync_fn):
            sync_fn()

    app.wizard_dry_run_var.trace_add("write", _on_run_hint_change)
    app.wizard_skip_mapping_wait_var.trace_add("write", _on_run_hint_change)

    # 长说明折叠 (A6: 默认收起)
    app._wizard_notes_visible = False
    app.wizard_notes_toggle = tk.Button(
        step3, text="▸ 运行说明（回滚边界/预检/计算等待）",
        command=app._wizard_toggle_notes,
        bg=theme["card"], fg=theme["muted"], relief=tk.FLAT,
        padx=0, pady=4, cursor="hand2", font=("Microsoft YaHei UI", 9),
        activebackground=theme["card"], activeforeground=theme["text"],
    )
    app.wizard_notes_toggle.pack(anchor="w", pady=(4, 0))

    app.wizard_notes_collapsible = tk.Frame(step3, bg=theme["card"])
    app.wizard_notes_label = tk.Label(
        app.wizard_notes_collapsible,
        text="说明：新站点从零建综合默认按「标准：3×Nomapping + 1×Mapping」一次建 4 张综合"
             "（-m1/-m4/-m10 + -Mapping，无需库里先有综合卡；-m1 与 -Mapping 配置不同，"
             "各自走一次 seed+element.pcm 直建，-m4/-m10 克隆 -m1；单张综合版式仅建 1 条）。"
             "生成工作簿时会用项目地形 tif 采样地面高程并开启 element.pcm；采样不到的元素会在预检里列出。"
             "「运行前全面预检」会在写入前检查目标库同名记录与 vault 既有文件，发现同名时提示选择「跳过/覆盖」。"
             "勾选「发送 CFD/综合计算」后会自动派发集群并等待结果落库（已有结果的对象自动跳过，不重发）。"
             "注意：只要有作业已派发到集群，失败时不会自动撤库回滚，需先确认作业终态再人工清理。",
        bg=theme["card"], fg=theme["muted"], font=("Microsoft YaHei UI", 9),
        anchor="w", justify="left", wraplength=wt_dpi.scale(980),
    )
    app.wizard_notes_label.pack(fill=tk.X, pady=(2, 4))
    if callable(reg):
        reg(app.wizard_notes_toggle)
        reg(app.wizard_notes_collapsible)

    # 主操作行：唯一突出主 CTA（开始/停止同位切换形态）+ 次级操作
    cta_row = tk.Frame(step3, bg=theme["card"])
    cta_row.pack(fill=tk.X, pady=(10, 0))
    app.btn_wizard_start = tk.Button(
        cta_row, text="▶ 开始构建", command=app._wizard_cta_clicked,
        bg=theme["success"], fg="#ffffff", relief=tk.FLAT, padx=28, pady=8,
        cursor="hand2", font=("Microsoft YaHei UI", 12, "bold"),
        activebackground=theme["success_hover"],
    )
    app.btn_wizard_start.pack(side=tk.LEFT)
    # 兼容既有引用/测试：不再独立建第二个按钮，同一控件在运行期切换为「⏹ 停止构建」。
    app.btn_wizard_stop = app.btn_wizard_start
    tk.Button(
        cta_row, text="打开输出目录", command=app._wizard_open_out_dir,
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=5,
        cursor="hand2", font=("Microsoft YaHei UI", 10),
        activebackground=theme["secondary_active"],
    ).pack(side=tk.LEFT, padx=(10, 0))
    tk.Button(
        cta_row, text="📋 查看日志", command=app.open_log_file,
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=5,
        cursor="hand2", font=("Microsoft YaHei UI", 10),
        activebackground=theme["secondary_active"],
    ).pack(side=tk.LEFT, padx=(8, 0))

    app.wizard_run_status_var = tk.StringVar(value="等待开始。")
    app.wizard_run_status_label = tk.Label(
        step3, textvariable=app.wizard_run_status_var, bg=theme["card"],
        fg=theme["muted"], font=("Microsoft YaHei UI", 10), anchor="w",
        justify="left", wraplength=wt_dpi.scale(980),
    )
    app.wizard_run_status_label.pack(fill=tk.X, pady=(7, 0))

    # 自绘进度条（Canvas）：圆角轨道 + 语义色填充 + 「第 n/14 步 · p%」文字。
    # 兼容 ttk.Progressbar 调用面（config/start/stop/pack/cget），见 progress_bar。
    app.wizard_progress = progress_bar(
        step3, theme=theme, maximum=len(app.WIZARD_STAGES), value=0,
    )
    app.wizard_progress.pack(fill=tk.X, pady=(6, 0))

    # 计算状态卡（2026-11-25）：嵌在进度条下面，复用 Simple 模式那张卡片的
    # 语义（wt_progress_card.build_compute_view），不另开窗口。CFD/综合计算的
    # 真实进度由 wt_gate_state 落盘，这里只显示，不做判据。
    app.wizard_compute_card = None
    try:
        from wt_progress_card import ComputeProgressCard
        app.wizard_compute_card = ComputeProgressCard(step3, theme=theme)
        app.wizard_compute_card.pack(fill=tk.X, pady=(6, 0))
    except Exception as exc:  # noqa: BLE001 —— 卡片只是装饰，失败不挡向导
        app._append_log("计算状态卡未启用：{}".format(exc), tag="warning")

    # 进度行：14 环节 2 列紧凑时间线 (左 1–7 步，右 8–14 步，高度减半)
    app.wizard_timeline_frame = tk.Frame(
        step3, bg=theme["panel_soft"],
        highlightthickness=1, highlightbackground=theme["border"],
        padx=12, pady=8,
    )
    app.wizard_timeline_frame.pack(fill=tk.X, pady=(8, 0))
    app.wizard_timeline_frame.columnconfigure(0, weight=1)
    app.wizard_timeline_frame.columnconfigure(1, weight=1)
    stage_wrap = app.wizard_timeline_frame
    app._wizard_stage_widgets = {}
    half = (len(app.WIZARD_STAGES) + 1) // 2
    for idx, (key, label) in enumerate(app.WIZARD_STAGES):
        col = 0 if idx < half else 1
        row_idx = idx if idx < half else idx - half
        cell = tk.Frame(app.wizard_timeline_frame, bg=theme["panel_soft"])
        cell.grid(row=row_idx, column=col, sticky="ew",
                  padx=(0, 14) if col == 0 else (14, 0), pady=2)
        dot = tk.Label(cell, text="●", bg=theme["panel_soft"],
                       fg=theme["border_dark"], font=("Microsoft YaHei UI", 9))
        dot.pack(side=tk.LEFT)
        stage_title = "{}. {}".format(idx + 1, label)
        tk.Label(cell, text=stage_title, bg=theme["panel_soft"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT, padx=(6, 0))
        status = tk.Label(cell, text="等待", bg=theme["panel_soft"], fg=theme["muted"],
                          font=("Microsoft YaHei UI", 9))
        status.pack(side=tk.RIGHT)
        app._wizard_stage_widgets[key] = {"dot": dot, "status": status, "cell": cell}
    app.wizard_timeline_items = app._wizard_stage_widgets

    # 合成步状态条 (wizard_extra_steps_bar: 表达链内插入发送步的启用状态，不计入 14 步分子)
    app.wizard_extra_steps_bar = tk.Frame(step3, bg=theme["card"])
    app.wizard_extra_steps_bar.pack(fill=tk.X, pady=(4, 0))
    app.wizard_chip_send_cfd = tk.Label(
        app.wizard_extra_steps_bar, text="",
        bg=theme["card"], fg=theme["muted"], font=("Microsoft YaHei UI", 9),
    )
    app.wizard_chip_send_cfd.pack(side=tk.LEFT, padx=(0, 10))
    app.wizard_chip_send_synthesis = tk.Label(
        app.wizard_extra_steps_bar, text="",
        bg=theme["card"], fg=theme["muted"], font=("Microsoft YaHei UI", 9),
    )
    app.wizard_chip_send_synthesis.pack(side=tk.LEFT)

    def _update_extra_steps_chips(*_):
        cfd_on = bool(app.wizard_send_cfd_var.get())
        syn_on = bool(app.wizard_send_synthesis_var.get())
        skip_mapping = bool(app.wizard_skip_mapping_wait_var.get())
        app.wizard_chip_send_cfd.config(
            text="▣ 发送 CFD 计算 · 已启用（链内插入，不计入 14 步）" if cfd_on
            else "☐ 发送 CFD 计算 · 未启用（不计入 14 步）",
            fg=theme["primary"] if cfd_on else theme["muted"],
        )
        app.wizard_chip_send_synthesis.config(
            text=("▣ 发送综合计算 · 已启用（链内插入，不计入 14 步）"
                  + ("；跳过等待 Mapping" if skip_mapping else "")) if syn_on
            else "☐ 发送综合计算 · 未启用（不计入 14 步）",
            fg=theme["primary"] if syn_on else theme["muted"],
        )

    app.wizard_send_cfd_var.trace_add("write", _update_extra_steps_chips)
    app.wizard_send_synthesis_var.trace_add("write", _update_extra_steps_chips)
    app.wizard_skip_mapping_wait_var.trace_add("write", _update_extra_steps_chips)

    # 运行选项互斥（2026-12-02）：「跳过综合分析」= 不建综合、不做导出，发送综合与
    # 跳过等待 Mapping 都失去意义；未勾「发送综合」时也没有等待可跳。UI 直接禁用，
    # 避免操作员勾出「看起来生效、实际被链忽略」的组合（启动时仍有同口径兜底）。
    _sync_guard = {"busy": False}

    def _sync_run_option_states(*_):
        if _sync_guard["busy"]:
            return
        _sync_guard["busy"] = True
        try:
            skip_syn = bool(app.wizard_skip_synthesis_var.get())
            syn_on = bool(app.wizard_send_synthesis_var.get())
            if skip_syn and syn_on:
                app.wizard_send_synthesis_var.set(False)
                syn_on = False
            if not syn_on and app.wizard_skip_mapping_wait_var.get():
                app.wizard_skip_mapping_wait_var.set(False)
            app.wizard_cb_send_synthesis.config(
                state=tk.DISABLED if skip_syn else tk.NORMAL)
            app.wizard_cb_skip_mapping_wait.config(
                state=tk.DISABLED if (skip_syn or not syn_on) else tk.NORMAL)
        finally:
            _sync_guard["busy"] = False
        _update_extra_steps_chips()

    app._wizard_sync_run_options = _sync_run_option_states
    app.wizard_skip_synthesis_var.trace_add("write", _sync_run_option_states)
    app.wizard_send_synthesis_var.trace_add("write", _sync_run_option_states)
    app.wizard_skip_mapping_wait_var.trace_add("write", _sync_run_option_states)
    _sync_run_option_states()
    _update_extra_steps_chips()

    # 结果（成功后展开）
    app.wizard_result_var = tk.StringVar(value="")
    app.wizard_result_frame = tk.Frame(
        outer, bg=theme["success_soft"], padx=14, pady=10,
        highlightthickness=1, highlightbackground=theme["success"],
    )
    app.wizard_result_label = tk.Label(
        app.wizard_result_frame, textvariable=app.wizard_result_var,
        bg=theme["success_soft"], fg=theme["success_text"],
        font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
        wraplength=wt_dpi.scale(980),
    )
    app.wizard_result_label.pack(fill=tk.X)

    # 失败卡片 (A7: wizard_fail_reason_card)
    app.wizard_fail_reason_card = tk.Frame(
        app.wizard_result_frame, bg=theme.get("danger_soft", "#fef2f2"),
        padx=10, pady=8, highlightthickness=1,
        highlightbackground=theme.get("danger", "#dc2626"),
    )
    app.wizard_fail_stage_label = tk.Label(
        app.wizard_fail_reason_card, text="",
        bg=theme.get("danger_soft", "#fef2f2"), fg=theme.get("danger_text", "#991b1b"),
        font=("Microsoft YaHei UI", 9, "bold"), anchor="w", justify="left",
    )
    app.wizard_fail_stage_label.pack(fill=tk.X)
    app.wizard_fail_reason_label = tk.Label(
        app.wizard_fail_reason_card, text="",
        bg=theme.get("danger_soft", "#fef2f2"), fg=theme.get("danger_text", "#991b1b"),
        font=("Microsoft YaHei UI", 9), anchor="w", justify="left", wraplength=wt_dpi.scale(960),
    )
    app.wizard_fail_reason_label.pack(fill=tk.X, pady=(2, 0))
    app.wizard_fail_next_label = tk.Label(
        app.wizard_fail_reason_card, text="",
        bg=theme.get("danger_soft", "#fef2f2"), fg=theme.get("text", "#1e293b"),
        font=("Microsoft YaHei UI", 9), anchor="w", justify="left", wraplength=wt_dpi.scale(960),
    )
    app.wizard_fail_next_label.pack(fill=tk.X, pady=(3, 0))

    # 结果动作行：失败时直接跳到分步执行对应环节，或打开运行日志
    app.wizard_actions_frame = tk.Frame(
        app.wizard_result_frame, bg=theme["success_soft"])
    app.wizard_actions_frame.pack(fill=tk.X, pady=(7, 0))
    app.btn_wizard_goto_fix = tk.Button(
        app.wizard_actions_frame, text="🛠 到分步修复",
        command=app._wizard_goto_fix, bg=theme["secondary"], fg=theme["text"],
        relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
        font=("Microsoft YaHei UI", 9, "bold"),
        activebackground=theme["secondary_active"],
    )
    # 失败后的续跑路径（2026-11-30）：先改参数，再沿用已完成对象继续跑。
    app.btn_wizard_fix_params = tk.Button(
        app.wizard_actions_frame, text="🛠 修正详细设置…",
        command=app._wizard_fix_params_after_failure,
        bg=theme["secondary"], fg=theme["text"],
        relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
        font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"],
    )
    app.btn_wizard_resume = tk.Button(
        app.wizard_actions_frame, text="↻ 续跑（沿用已完成对象）",
        command=app._wizard_resume_after_failure,
        bg=theme["primary"], fg="#ffffff",
        relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
        font=("Microsoft YaHei UI", 9, "bold"),
        activebackground=theme["primary_hover"],
    )
    tk.Button(
        app.wizard_actions_frame, text="📋 打开运行日志",
        command=app.open_log_file, bg=theme["secondary"], fg=theme["text"],
        relief=tk.FLAT, padx=12, pady=4, cursor="hand2",
        font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"],
    ).pack(side=tk.LEFT, padx=(6, 0))

    # 底部导航：让用户知道单步和高级入口在哪
    footer = tk.Frame(outer, bg=theme["bg"])
    app._wizard_footer = footer
    footer.pack(fill=tk.X, pady=(6, 0))
    footer_note = tk.Label(
        footer, text="单环节修复请用「分步修复」；流程模板与日志在「高级模式」。",
        bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 9),
    )
    footer_note.pack(side=tk.LEFT)
    if callable(reg):
        reg(footer_note)
    tk.Button(
        footer, text="🧩 分步与批量", command=lambda: app._switch_ui_mode("simple"),
        bg=theme["secondary"], fg=theme["text"], relief=tk.FLAT, padx=12, pady=4,
        cursor="hand2", font=("Microsoft YaHei UI", 9),
        activebackground=theme["secondary_active"],
    ).pack(side=tk.RIGHT)

    app._wizard_running = False
    app._wizard_preparing = False
    app._wizard_last_out_dir = ""
    app._wizard_last_error = ""
    app._wizard_done_steps = 0
    try:
        app._wizard_update_prod_views()
        app._wizard_update_cta_state()
        # 启动时 __init__ 已解析过项目摘要（parsed_project_info）：这里直接复用，
        # 不再同步重扫项目目录；真正需要刷新时由 _wizard_refresh 统一解析一次。
        app._wizard_update_mat_card(
            getattr(app, "project_work_dir", ""),
            summary=getattr(app, "parsed_project_info", summary_unset),
        )
    except Exception:
        pass
    # 刷新调度只保留 __init__ 按初始模式安排的那一次；此处不再重复 after，
    # 否则向导首屏会跑两次 _wizard_refresh（P0-2）。
    # P4：焦点环 + Enter/Esc 闭环。都只加键盘路径，鼠标行为与回调不变。
    try:
        app._wizard_install_focus_ring(inner)
    except Exception:  # noqa: BLE001 —— 外观增强失败不挡面板
        pass
    try:
        app._wizard_bind_keyboard()
    except Exception:  # noqa: BLE001 —— 键盘钩子失败不挡面板
        pass
    for card_widget, tint_key, border_key in (
        (app._wizard_step1_card, "card_step1", "card_step1_border"),
        (app._wizard_step2_card, "card_step2", "card_step2_border"),
        (app._wizard_step3_card, "card_step3", "card_step3_border"),
    ):
        _tint_subtree(card_widget, theme.get(tint_key), theme.get(border_key), theme)

    # 自动模式遮罩：覆盖整个向导手工区域，避免运行中误改参数；遮罩卡片内嵌
    # 7 步可视化进度，由 LauncherApp._auto_mode_update_status 每 2 秒刷新。
    card_bg = theme["card"]
    border_color = theme.get("border_dark", "#cbd5e1")
    muted = theme.get("muted", "#64748b")
    text_color = theme.get("text", "#0f172a")
    text_secondary = theme.get("text_secondary", "#334155")
    mask_width_px = wt_dpi.scale(600)
    mask = tk.Frame(wizard_body, bg=theme["bg"], takefocus=1)
    mask_card = tk.Frame(
        mask, bg=card_bg, padx=wt_dpi.scale(30), pady=wt_dpi.scale(22),
        highlightthickness=1, highlightbackground=border_color,
    )
    mask_card.place(relx=0.5, y=wt_dpi.scale(90), anchor="n")

    head = tk.Frame(mask_card, bg=card_bg)
    head.pack(fill=tk.X)
    tk.Label(
        head, text="🔒 自动模式",
        font=("Microsoft YaHei UI", 11, "bold"), bg=card_bg,
        fg=theme.get("primary", "#2563eb"),
    ).pack(side=tk.LEFT)
    app._auto_mask_badge = tk.Label(
        head, text="等待任务", bg=theme.get("primary_soft", "#dbeafe"),
        fg=theme.get("primary_text", "#1e40af"),
        font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2,
    )
    app._auto_mask_badge.pack(side=tk.RIGHT)

    app._auto_mask_title_var = tk.StringVar(value="等待平台下发任务")
    tk.Label(
        mask_card, textvariable=app._auto_mask_title_var,
        font=("Microsoft YaHei UI", 14, "bold"), bg=card_bg,
        fg=text_color, anchor="w", justify="left",
        wraplength=mask_width_px,
    ).pack(fill=tk.X, pady=(wt_dpi.scale(8), wt_dpi.scale(2)))

    app._auto_mask_meta_var = tk.StringVar(
        value="平台开始信号 POST 后自动进入全链构建")
    tk.Label(
        mask_card, textvariable=app._auto_mask_meta_var,
        font=("Microsoft YaHei UI", 9), bg=card_bg, fg=muted,
        anchor="w", justify="left", wraplength=mask_width_px,
    ).pack(fill=tk.X)

    steps_row = tk.Frame(mask_card, bg=card_bg)
    steps_row.pack(fill=tk.X, pady=(wt_dpi.scale(12), wt_dpi.scale(2)))
    app._auto_mask_steps = []
    for idx, (_step_key, step_label) in enumerate(
            wt_auto_mode.AUTO_PROGRESS_STEPS):
        steps_row.columnconfigure(idx, weight=1, uniform="auto_mask_step")
        step_lbl = tk.Label(
            steps_row, text="{} {}".format(idx + 1, step_label),
            bg=theme.get("panel_soft", "#f8fafc"), fg=muted,
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=wt_dpi.scale(2), pady=wt_dpi.scale(4),
            anchor="center", justify="center", wraplength=wt_dpi.scale(76),
        )
        step_lbl.grid(
            row=0, column=idx, sticky="ew",
            padx=(0 if idx == 0 else 2, 0 if idx == 6 else 2))
        app._auto_mask_steps.append(step_lbl)

    app._auto_mask_progress = progress_bar(
        mask_card, theme=theme, maximum=100, value=0,
        width=mask_width_px, height=wt_dpi.scale(24), bg=card_bg,
    )
    app._auto_mask_progress.pack(fill=tk.X, pady=(wt_dpi.scale(8), 0))

    app._auto_mask_message_var = tk.StringVar(
        value="平台开始信号 POST 后自动进入全链构建。")
    tk.Label(
        mask_card, textvariable=app._auto_mask_message_var,
        font=("Microsoft YaHei UI", 9), bg=card_bg, fg=text_secondary,
        anchor="w", justify="left", wraplength=mask_width_px,
    ).pack(fill=tk.X, pady=(wt_dpi.scale(8), 0))

    app._auto_mask_alert_frame = tk.Frame(
        mask_card, bg=theme.get("warning_soft", "#fef3c7"),
        padx=wt_dpi.scale(10), pady=wt_dpi.scale(7),
        highlightthickness=1,
        highlightbackground=theme.get("warning", "#d97706"),
    )
    app._auto_mask_alert_var = tk.StringVar(value="")
    app._auto_mask_alert_label = tk.Label(
        app._auto_mask_alert_frame, textvariable=app._auto_mask_alert_var,
        bg=theme.get("warning_soft", "#fef3c7"),
        fg=theme.get("warning_text", "#92400e"),
        font=("Microsoft YaHei UI", 9, "bold"), anchor="w", justify="left",
        wraplength=mask_width_px - wt_dpi.scale(24),
    )
    app._auto_mask_alert_label.pack(fill=tk.X)

    app._auto_mask_actions = tk.Frame(mask_card, bg=card_bg)
    app._auto_mask_actions.pack(fill=tk.X, pady=(wt_dpi.scale(10), 0))
    app._auto_mask_resume_btn = tk.Button(
        app._auto_mask_actions, text="↻ 继续此任务（补齐 00-原始输入 后）",
        command=app._auto_mode_resume,
        bg=theme.get("warning", "#d97706"), fg="#ffffff", relief=tk.FLAT,
        padx=wt_dpi.scale(14), pady=wt_dpi.scale(5), cursor="hand2",
        font=("Microsoft YaHei UI", 9, "bold"), takefocus=1,
        activebackground=theme.get("warning_hover", "#b45309"),
        activeforeground="#ffffff",
    )
    tk.Label(
        mask_card,
        text="项目构建向导已锁定，手动参数与运行选项暂时不可编辑；"
             "如需调整参数，请把上方开关切回「手动」。",
        font=("Microsoft YaHei UI", 8), bg=card_bg, fg=muted,
        anchor="w", justify="left", wraplength=mask_width_px,
    ).pack(fill=tk.X, pady=(wt_dpi.scale(6), 0))

    app._wizard_auto_mask = mask
    app._wizard_mask_takefocus = {}
    seed_paint = getattr(app, "_auto_mode_paint_mask_progress", None)
    if callable(seed_paint):
        try:
            seed_paint(wt_auto_mode.format_auto_mode_progress(
                getattr(app, "_auto_mode_last_snapshot", None)))
        except Exception:  # noqa: BLE001 —— 初始进度绘制失败不阻断面板
            pass
    apply_mask = getattr(app, "_wizard_apply_auto_mask", None)
    if callable(apply_mask):
        try:
            apply_mask(bool(getattr(app, "auto_mode_enabled", False)))
        except Exception:  # noqa: BLE001 —— 遮罩失败不阻断面板
            pass
    sync_more = getattr(app, "_wizard_sync_more_menu_state", None)
    if callable(sync_more):
        try:
            sync_more()
        except Exception:  # noqa: BLE001
            pass
    sync_hint = getattr(app, "_wizard_sync_run_hint", None)
    if callable(sync_hint):
        try:
            sync_hint()
        except Exception:  # noqa: BLE001
            pass
    capture = getattr(app, "_ui_notes_capture_layout", None)
    if callable(capture):
        capture()
    refresh = getattr(app, "_refresh_ui_notes", None)
    if callable(refresh):
        refresh()

