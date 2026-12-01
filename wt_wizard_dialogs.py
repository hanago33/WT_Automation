# encoding: utf-8
"""WT Automation 全链构建向导专用对话框模块。"""

import tkinter as tk

import wt_dpi
import wt_theme


class DangerConfirmDialog:
    """生产主库写入的危险操作确认模态对话框。

    必须手输目标库名逐字匹配（忽略首尾空白与大小写）才激活「确认写入」；
    默认焦点停在「取消」按钮，Esc 或关闭窗口直接返回 False，防止误触。
    """

    def __init__(self, parent, db_name, detail=None, note="", title="确认写入主库"):
        self.parent = parent
        self.db_name = str(db_name or "").strip()
        self.detail = str(detail or "").strip()
        self.note = str(note or "").strip()
        self.title = str(title or "确认写入主库")
        self.result = False
        self.theme = wt_theme.get_palette()
        # show() 期间填充（键盘路径与单测都从这里取状态）
        self._win = None
        self._btn_confirm = None
        self._btn_cancel = None
        self._entry_var = None
        self._done = {"flag": False}

    def show(self) -> bool:
        if not self.parent:
            return False

        win = tk.Toplevel(self.parent)
        win.title(self.title)
        win.transient(self.parent)
        win.resizable(False, False)

        theme = self.theme
        win.configure(bg=theme["surface"])

        # P1-3：minsize/文字折行长度都按 DPI 系数缩放；窗口高度按实际内容
        # 需求自适应，避免高缩放（200%）长文本把底部按钮挤出可视区。
        wrap_width = wt_dpi.scale(440)
        danger_bg = theme["danger"]
        disabled_bg = theme.get("secondary", "#f1f5f9")
        disabled_fg = theme.get("muted", "#94a3b8")

        # 头部危险警示栏
        header_frame = tk.Frame(win, bg=theme["danger"], padx=16, pady=12)
        header_frame.pack(fill=tk.X)
        tk.Label(
            header_frame,
            text="⚠ 高危操作：确认写入生产主库",
            font=("Microsoft YaHei UI", 11, "bold"),
            bg=theme["danger"],
            fg="#ffffff",
        ).pack(anchor="w")

        body_frame = tk.Frame(win, bg=theme["surface"], padx=20, pady=16)
        body_frame.pack(fill=tk.BOTH, expand=True)

        # 目标库提示盒
        db_box = tk.Frame(
            body_frame,
            bg=theme.get("card_hover", "#f1f5f9"),
            padx=10,
            pady=8,
            highlightbackground=theme["border"],
            highlightthickness=1,
        )
        db_box.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            db_box,
            text=f"目标数据库: {self.db_name} (MUP 生产主库)",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg=theme.get("card_hover", "#f1f5f9"),
            fg=theme["danger"],
        ).pack(anchor="w")

        # 业务详细说明 (detail 原文)
        if self.detail:
            tk.Label(
                body_frame,
                text=self.detail,
                font=("Microsoft YaHei UI", 9),
                bg=theme["surface"],
                fg=theme["text"],
                wraplength=wrap_width,
                justify=tk.LEFT,
            ).pack(anchor="w", pady=(0, 8))

        # 附加说明 (如全链构建会话授权提示 note)
        if self.note:
            tk.Label(
                body_frame,
                text=self.note,
                font=("Microsoft YaHei UI", 9),
                bg=theme["surface"],
                fg=theme["muted"],
                wraplength=wrap_width,
                justify=tk.LEFT,
            ).pack(anchor="w", pady=(0, 10))

        # 手输库名提示与输入框
        tk.Label(
            body_frame,
            text=f"确认请在下方输入库名「{self.db_name}」：",
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=theme["surface"],
            fg=theme["text"],
        ).pack(anchor="w", pady=(4, 4))

        entry_var = tk.StringVar()
        entry = tk.Entry(
            body_frame,
            textvariable=entry_var,
            font=("Consolas", 10),
            bg=theme["surface"],
            fg=theme["text"],
            relief=tk.SOLID,
            bd=1,
        )
        entry.pack(fill=tk.X, ipady=4, pady=(0, 16))

        # 底部按钮栏
        btn_frame = tk.Frame(body_frame, bg=theme["surface"])
        btn_frame.pack(fill=tk.X, pady=(8, 0))

        btn_confirm = tk.Button(
            btn_frame,
            text="确认写入",
            state=tk.DISABLED,
            # P2-1：禁用态用弱化底色，不能再显示"危险红"，否则看起来像可点按钮。
            bg=disabled_bg,
            fg=disabled_fg,
            activebackground=theme.get("danger_hover", "#b91c1c"),
            relief=tk.FLAT,
            padx=14,
            pady=5,
            cursor="arrow",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        btn_confirm.pack(side=tk.RIGHT, padx=(8, 0))

        btn_cancel = tk.Button(
            btn_frame,
            text="取消 (Esc)",
            bg=theme.get("secondary", "#f1f5f9"),
            fg=theme["text"],
            activebackground=theme.get("secondary_active", "#e2e8f0"),
            relief=tk.FLAT,
            padx=14,
            pady=5,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        )
        btn_cancel.pack(side=tk.RIGHT)

        def _on_text_change(*_args):
            typed = entry_var.get().strip().lower()
            expected = self.db_name.strip().lower()
            if typed and typed == expected:
                btn_confirm.config(state=tk.NORMAL, bg=danger_bg, fg="#ffffff",
                                   cursor="hand2")
            else:
                btn_confirm.config(state=tk.DISABLED, bg=disabled_bg, fg=disabled_fg,
                                   cursor="arrow")

        entry_var.trace_add("write", _on_text_change)
        _on_text_change()

        _done = {"flag": False}
        # 供键盘路径与单测复用的状态：窗口/确认按钮/已完成标记
        self._win = win
        self._btn_confirm = btn_confirm
        self._btn_cancel = btn_cancel
        self._entry_var = entry_var
        self._done = _done

        def _do_confirm():
            if _done["flag"]:
                return
            _done["flag"] = True
            self.result = True
            win.destroy()

        def _do_cancel():
            if _done["flag"]:
                return
            _done["flag"] = True
            self.result = False
            win.destroy()

        btn_confirm.config(command=_do_confirm)
        btn_cancel.config(command=_do_cancel)

        win.protocol("WM_DELETE_WINDOW", _do_cancel)
        win.bind("<Escape>", lambda _e: _do_cancel())

        def _on_enter(_event=None):
            # 只认「确认按钮已点亮」这一种情形：禁用态下 Enter 什么都不做，
            # 键盘绕不过「逐字输入库名」这道闸门。
            if _done["flag"]:
                return "break"
            try:
                enabled = btn_confirm.cget("state") == tk.NORMAL
            except Exception:  # noqa: BLE001 —— 窗口已销毁
                return "break"
            if enabled:
                _do_confirm()
            return "break"

        self._request_confirm = _on_enter
        self.confirm_enabled = lambda: btn_confirm.cget("state") == tk.NORMAL

        entry.bind("<Return>", _on_enter)
        win.bind("<Return>", _on_enter)
        win.bind("<KP_Enter>", _on_enter)

        # P4：焦点可见（浅色主题下不靠系统细边）。
        idle = theme.get("border", "#e2e8f0")
        active = theme.get("border_focus", "#3b82f6")
        for widget in (entry, btn_cancel, btn_confirm):
            try:
                widget.config(highlightthickness=2, highlightbackground=idle,
                              highlightcolor=active)
                widget.bind(
                    "<FocusIn>",
                    lambda _e, w=widget: w.config(highlightbackground=active),
                    add="+")
                widget.bind(
                    "<FocusOut>",
                    lambda _e, w=widget: w.config(highlightbackground=idle),
                    add="+")
            except Exception:  # noqa: BLE001 —— 个别平台不支持高亮参数
                pass

        # 默认焦点停在取消按钮，防止误按 Enter 触发写入
        btn_cancel.focus_set()

        try:
            base_w = wt_dpi.scale(480)
            base_h = wt_dpi.scale(360)
            win.minsize(wt_dpi.scale(420), wt_dpi.scale(320))
            # 尺寸已是真实像素（scale 过），用 raw_geometry 绕过全局 geometry
            # 补丁，避免二次缩放。
            wt_dpi.raw_geometry(win, "%dx%d" % (base_w, base_h))
            win.update_idletasks()
            # 长文本/高缩放下按内容需求扩窗，保证底部按钮始终可见。
            req_w = max(base_w, win.winfo_reqwidth())
            req_h = max(base_h, win.winfo_reqheight())
            if req_w != win.winfo_width() or req_h != win.winfo_height():
                wt_dpi.raw_geometry(win, "%dx%d" % (req_w, req_h))
                win.update_idletasks()
            pw = self.parent.winfo_width()
            ph = self.parent.winfo_height()
            px = self.parent.winfo_rootx()
            py = self.parent.winfo_rooty()
            ww = win.winfo_width()
            wh = win.winfo_height()
            x = px + max(0, (pw - ww) // 2)
            y = py + max(0, (ph - wh) // 2)
            win.geometry(f"+{x}+{y}")
        except Exception:
            pass

        win.grab_set()
        self.parent.wait_window(win)
        return self.result
