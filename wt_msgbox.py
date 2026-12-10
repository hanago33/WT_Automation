# encoding: utf-8
"""统一消息对话框（Tk）：可读字号 + 摘要/更多信息。

替代 ``tkinter.messagebox`` 的原生弹窗。原生消息框使用系统小字号、不换行排版，
长信息（路径、堆栈、逐条校验结果）几乎无法阅读。本模块提供同名同参函数：

    import wt_msgbox as messagebox
    messagebox.showerror("导出失败", "……", parent=win)

行为：

* 短消息：直接显示，正文 11pt、行距放宽，窄屏自动换行；
* 长消息：先显示 1~4 行摘要，其余收进「更多信息」，点击后展开可滚动的全文；
* 任何消息都可一键「复制」，方便把报错原样发给维护方；
* 返回值与 ``tkinter.messagebox`` 完全一致（"ok" / True / False / None / "yes" / "no"）。

如果 Tk 不可用（无显示、Toplevel 创建失败），退回到原生 ``tkinter.messagebox``，
保证自动化脚本里的调用不会因为界面问题而断链。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox as _native
from tkinter import ttk

# 与 tkinter.messagebox 对齐的常量，供调用方 `messagebox.WARNING` 之类引用。
ERROR = "error"
INFO = "info"
QUESTION = "question"
WARNING = "warning"

# 摘要阈值：超过任一阈值就走「摘要 + 更多信息」。
_SUMMARY_MAX_LINES = 4
_SUMMARY_MAX_CHARS = 260

_KIND_LABEL = {
    INFO: "提示",
    WARNING: "警告",
    ERROR: "错误",
    QUESTION: "确认",
}

_KIND_BADGE = {
    INFO: ("i", "#1565c0"),
    WARNING: ("!", "#d48806"),
    ERROR: ("×", "#c62828"),
    QUESTION: ("?", "#1565c0"),
}

_BODY_FONT = ("Microsoft YaHei UI", 11)
_TITLE_FONT = ("Microsoft YaHei UI", 12, "bold")
_DETAIL_FONT = ("Microsoft YaHei UI", 10)


def split_message(message: str) -> tuple[str, str]:
    """把消息拆成（摘要, 全文）。

    全文为空表示不需要「更多信息」；否则摘要只保留开头几行，全文进可展开区域。
    """
    text = (message or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not text.strip():
        return "", ""
    lines = text.split("\n")
    if len(lines) <= _SUMMARY_MAX_LINES and len(text) <= _SUMMARY_MAX_CHARS:
        return text, ""

    # 优先在第一个空行处切开：多数报错的信息结构是“一句话结论 + 空行 + 明细”。
    cut = None
    for idx, line in enumerate(lines[1:], start=1):
        if not line.strip():
            cut = idx
            break
    if cut is None:
        cut = min(len(lines), _SUMMARY_MAX_LINES)

    summary = "\n".join(lines[:cut]).strip()
    if len(summary) > _SUMMARY_MAX_CHARS:
        summary = summary[: _SUMMARY_MAX_CHARS].rstrip() + "…"
    if not summary:
        summary, cut = text[:_SUMMARY_MAX_CHARS].rstrip() + "…", len(lines)
    return summary, text


class _MessageDialog:
    """单实例模态对话框；除外观外不改调用方语义。"""

    def __init__(
        self,
        *,
        title: str,
        message: str,
        kind: str,
        buttons: list[tuple[str, object]],
        default: object,
        parent=None,
        detail: str = "",
    ):
        self.result = buttons[0][1] if buttons else "ok"
        self._default = default
        self._buttons = buttons
        self._summary, self._detail = split_message(message)
        if detail:
            self._detail = (self._detail + "\n\n" + detail).strip() if self._detail else detail
            if not self._summary:
                self._summary = _first_line(detail)
        if not self._summary and self._detail:
            self._summary = _first_line(self._detail)

        self.window = tk.Toplevel(parent) if parent is not None else tk.Toplevel()
        self.window.withdraw()
        self.window.title(title or _KIND_LABEL.get(kind, "提示"))
        self.window.configure(bg="#ffffff")
        self.window.resizable(True, True)

        self._scale = 1.0
        try:
            self._scale = max(1.0, self.window.winfo_fpixels("1i") / 96.0)
        except tk.TclError:
            self._scale = 1.0

        self._build(kind)
        self._center(parent)
        self.window.deiconify()
        try:
            self.window.transient(parent) if parent is not None else None
            self.window.grab_set()
            self.window.focus_force()
        except tk.TclError:
            pass

    # -- 布局 ---------------------------------------------------------------

    def _px(self, value: float) -> int:
        return int(round(value * self._scale))

    def _build(self, kind: str) -> None:
        outer = tk.Frame(self.window, bg="#ffffff", padx=self._px(22), pady=self._px(18))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(1, weight=1)
        outer.rowconfigure(2, weight=1)

        badge_text, badge_color = _KIND_BADGE.get(kind, _KIND_BADGE[INFO])
        size = self._px(34)
        canvas = tk.Canvas(
            outer, width=size, height=size, bg="#ffffff",
            highlightthickness=0, bd=0,
        )
        canvas.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, self._px(14)))
        canvas.create_oval(1, 1, size - 1, size - 1, fill=badge_color, outline="")
        canvas.create_text(
            size / 2, size / 2 - self._px(1), text=badge_text, fill="#ffffff",
            font=("Microsoft YaHei UI", max(12, int(15 * self._scale)), "bold"),
        )

        headline = _KIND_LABEL.get(kind, "提示")
        tk.Label(
            outer, text=headline, bg="#ffffff", fg="#1f1f1f",
            font=_TITLE_FONT, anchor="w", justify="left",
        ).grid(row=0, column=1, sticky="w")

        self._wrap = self._px(560)
        self._summary_label = tk.Label(
            outer, text=self._summary, bg="#ffffff", fg="#333333",
            font=_BODY_FONT, anchor="w", justify="left",
            wraplength=self._wrap, pady=self._px(6),
        )
        self._summary_label.grid(row=1, column=1, sticky="we", pady=(self._px(8), 0))

        # 更多信息区（默认不布局，点「更多信息」后再挂到 row=2）
        self._detail_box = tk.Frame(outer, bg="#ffffff")
        self._detail_box.columnconfigure(0, weight=1)
        self._detail_box.rowconfigure(0, weight=1)
        self._detail_text = tk.Text(
            self._detail_box, wrap="word", font=_DETAIL_FONT,
            bg="#f7f8fa", fg="#262626", relief="flat", bd=0,
            padx=self._px(10), pady=self._px(8), height=12,
            insertwidth=0, cursor="arrow",
        )
        self._detail_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self._detail_box, orient="vertical", command=self._detail_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self._detail_text.configure(yscrollcommand=scroll.set)
        self._detail_text.insert("1.0", self._detail)
        # 只读但可选中：按键被拦住，鼠标仍可框选后 Ctrl+C。
        self._detail_text.bind("<Key>", lambda _e: "break")
        self._detail_open = False

        # 底部按钮行
        footer = tk.Frame(outer, bg="#ffffff")
        footer.grid(row=3, column=0, columnspan=2, sticky="we", pady=(self._px(14), 0))
        footer.columnconfigure(1, weight=1)

        self._copy_btn = ttk.Button(footer, text="复制", width=8, command=self._copy)
        self._copy_btn.grid(row=0, column=0, sticky="w")

        self._more_btn = None
        if self._detail:
            self._more_btn = ttk.Button(
                footer, text="更多信息 ▾", width=14, command=self._toggle_detail)
            self._more_btn.grid(row=0, column=2, padx=(0, self._px(8)))

        for idx, (label, value) in enumerate(reversed(self._buttons)):
            btn = ttk.Button(footer, text=label, width=10, command=lambda v=value: self._finish(v))
            btn.grid(row=0, column=3 + idx, padx=(self._px(8), 0))
            if value == self._default:
                btn.bind("<Return>", lambda _e, v=value: self._finish(v))
                try:
                    btn.focus_set()
                except tk.TclError:
                    pass

        self.window.bind("<Escape>", lambda _e: self._finish(self._cancel_value()))
        self.window.protocol("WM_DELETE_WINDOW", lambda: self._finish(self._cancel_value()))

        # 初始宽度：按摘要长度估算，并受屏幕限制。
        est = max(len(line) for line in (self._summary or "").split("\n")) if self._summary else 20
        width = min(max(460, est * self._px(9.5)), 760, self._screen_width() - self._px(80))
        self._width = int(width)

    # -- 行为 ---------------------------------------------------------------

    def _screen_width(self) -> int:
        try:
            return self.window.winfo_screenwidth()
        except tk.TclError:
            return 1920

    def _cancel_value(self):
        """Esc / 关闭窗口时的返回值：取消 > 否 > 默认。"""
        values = [value for _label, value in self._buttons]
        if None in values:
            return None
        if False in values:
            return False
        if "no" in values:
            return "no"
        return self.result

    def _toggle_detail(self) -> None:
        self._detail_open = not self._detail_open
        if self._detail_open:
            self._detail_box.grid(
                row=2, column=0, columnspan=2, sticky="nsew", pady=(self._px(12), 0))
            self._more_btn.configure(text="收起 ▴")
        else:
            self._detail_box.grid_forget()
            self._more_btn.configure(text="更多信息 ▾")
        self._resize_to_fit()

    def _resize_to_fit(self) -> None:
        """展开/收起后按内容重设窗口大小，保持左上角不动。"""
        self.window.update_idletasks()
        width = max(self._width, self.window.winfo_reqwidth())
        height = min(self.window.winfo_reqheight(), self.window.winfo_screenheight() - self._px(120))
        _apply_geometry(
            self.window, width, height,
            self.window.winfo_rootx(), self.window.winfo_rooty())

    def _copy(self) -> None:
        text = self._summary if not self._detail else (self._summary + "\n\n" + self._detail)
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append(text)
        except tk.TclError:
            return
        self._copy_btn.configure(text="已复制")
        self.window.after(1200, lambda: self._copy_btn.configure(text="复制"))

    def _finish(self, value) -> None:
        self.result = value
        try:
            self.window.grab_release()
        except tk.TclError:
            pass
        self.window.destroy()

    def _center(self, parent) -> None:
        self.window.update_idletasks()
        width = self._px(48) + self._wrap + self._px(50)
        height = self.window.winfo_reqheight()
        sw = self.window.winfo_screenwidth()
        sh = self.window.winfo_screenheight()
        width = min(max(width, self._px(420)), max(320, sw - self._px(60)))
        height = min(height, max(240, sh - self._px(120)))
        x, y = None, None
        if parent is not None:
            try:
                px = parent.winfo_rootx()
                py = parent.winfo_rooty()
                pw = parent.winfo_width()
                ph = parent.winfo_height()
                if pw > 1 and ph > 1:
                    x = px + (pw - width) // 2
                    y = py + (ph - height) // 3
            except tk.TclError:
                x = y = None
        if x is None:
            x = (sw - width) // 2
            y = (sh - height) // 3
        x = max(0, min(x, sw - width))
        y = max(0, min(y, sh - height))
        _apply_geometry(self.window, width, height, x, y)
        self.window.minsize(self._px(360), self._px(180))

    def show(self):
        self.window.wait_window()
        return self.result


def _apply_geometry(window, width: int, height: int, x: int, y: int) -> None:
    """按已换算好的像素设置窗口几何。

    ``wt_dpi.compute_scale`` 会 monkeypatch ``tk.Wm.geometry``，把 ``WxH`` 再乘一次
    缩放系数；本模块的尺寸已经乘过 ``winfo_fpixels``，必须走原始实现，否则高 DPI 下
    会放大两次。
    """
    value = "%dx%d+%d+%d" % (int(width), int(height), int(x), int(y))
    original = None
    try:
        import wt_dpi
        original = getattr(wt_dpi, "_ORIG_GEOMETRY", None)
    except Exception:  # noqa: BLE001 —— 没有 wt_dpi 时按普通 tkinter 处理
        original = None
    if original is not None:
        original(window, value)
    else:
        window.geometry(value)


def _first_line(text: str) -> str:
    line = (text or "").strip().split("\n", 1)[0].strip()
    if len(line) > _SUMMARY_MAX_CHARS:
        line = line[:_SUMMARY_MAX_CHARS].rstrip() + "…"
    return line


def _show(kind: str, title, message, options: dict):
    parent = options.get("parent")
    detail = options.get("detail") or ""
    buttons = options.get("_buttons") or [("确定", "ok")]
    default = options.get("_default", buttons[0][1])
    try:
        return _MessageDialog(
            title=title or "",
            message=message if isinstance(message, str) else str(message),
            kind=kind,
            buttons=buttons,
            default=default,
            parent=parent,
            detail=detail,
        ).show()
    except Exception:  # noqa: BLE001 —— 界面问题绝不能吞掉业务流程
        native = {
            INFO: _native.showinfo,
            WARNING: _native.showwarning,
            ERROR: _native.showerror,
            QUESTION: _native.askquestion,
        }[kind]
        kwargs = {k: v for k, v in options.items() if not k.startswith("_")}
        return native(title, message, **kwargs)


# -- 与 tkinter.messagebox 对齐的公开函数 -----------------------------------


def showinfo(title=None, message=None, **options):
    return _show(INFO, title, message, options)


def showwarning(title=None, message=None, **options):
    return _show(WARNING, title, message, options)


def showerror(title=None, message=None, **options):
    return _show(ERROR, title, message, options)


def askyesno(title=None, message=None, **options):
    default = options.get("default", "yes")
    options["_buttons"] = [("是", True), ("否", False)]
    options["_default"] = True if str(default).lower() == "yes" else False
    return _ask(QUESTION, title, message, options)


def askquestion(title=None, message=None, **options):
    default = options.get("default", "yes")
    options["_buttons"] = [("是", "yes"), ("否", "no")]
    options["_default"] = "yes" if str(default).lower() == "yes" else "no"
    return _ask(QUESTION, title, message, options)


def askokcancel(title=None, message=None, **options):
    options["_buttons"] = [("确定", True), ("取消", False)]
    options["_default"] = True
    return _ask(QUESTION, title, message, options)


def askretrycancel(title=None, message=None, **options):
    options["_buttons"] = [("重试", True), ("取消", False)]
    options["_default"] = True
    return _ask(QUESTION, title, message, options)


def askyesnocancel(title=None, message=None, **options):
    default = options.get("default", "yes")
    options["_buttons"] = [("是", True), ("否", False), ("取消", None)]
    options["_default"] = {"no": False, "cancel": None}.get(str(default).lower(), True)
    return _ask(QUESTION, title, message, options)


def _ask(kind: str, title, message, options: dict):
    options.setdefault("_default", options.get("_buttons")[0][1])
    return _show(kind, title, message, options)
