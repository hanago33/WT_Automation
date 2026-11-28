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

    def show(self) -> bool:
        if not self.parent:
            return False

        win = tk.Toplevel(self.parent)
        win.title(self.title)
        win.transient(self.parent)
        win.resizable(False, False)

        theme = self.theme
        win.configure(bg=theme["surface"])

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
                wraplength=440,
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
                wraplength=440,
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
            bg=theme["danger"],
            fg="#ffffff",
            activebackground=theme.get("danger_hover", "#b91c1c"),
            relief=tk.FLAT,
            padx=14,
            pady=5,
            cursor="hand2",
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
                btn_confirm.config(state=tk.NORMAL)
            else:
                btn_confirm.config(state=tk.DISABLED)

        entry_var.trace_add("write", _on_text_change)

        def _do_confirm():
            self.result = True
            win.destroy()

        def _do_cancel():
            self.result = False
            win.destroy()

        btn_confirm.config(command=_do_confirm)
        btn_cancel.config(command=_do_cancel)

        win.protocol("WM_DELETE_WINDOW", _do_cancel)
        win.bind("<Escape>", lambda _e: _do_cancel())

        def _on_enter(_event):
            if btn_confirm.cget("state") == tk.NORMAL:
                _do_confirm()

        entry.bind("<Return>", _on_enter)

        # 默认焦点停在取消按钮，防止误按 Enter 触发写入
        btn_cancel.focus_set()

        try:
            wt_dpi.geometry(win, 480, 360)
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
