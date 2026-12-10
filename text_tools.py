# encoding: utf-8
"""
text_tools.py —— 文本与数据处理工作台（现代化 UI 版本）

卡片一：TXT 合并
  - 选择多个 txt 文件 / 文件夹，按列表顺序合并成一个 txt 文档
  - 合并方式：直接接在末尾 / 新起一行再接
  - 可选：文件名作为章节标题、自定义分隔符、去重空行、按文件名排序
  - 输出编码可选：UTF-8 / GBK
  - 支持拖拽添加文件（优先 TkinterDnD，备用 pywin32 OLE 拖拽，均不可用时优雅降级）
  - 现代化视觉：高 DPI 自动感知、Slate 调色板、圆角卡片、平滑 Hover 动效、空态占位引导

卡片二：CSV 转换
  - 选择多个 CSV 文件 / 文件夹
  - 自动识别编码（UTF-16/UTF-8/GBK 等）与分隔符（逗号/分号/制表符）
  - 转换类型：转 XLSX / 转 TXT
  - 转 XLSX 可选合并为单个工作簿（多工作表）或单工作表纵向追加
  - 参数联动与批量覆盖冲突预扫描策略
  - 进度条 + 线程安全日志

卡片三：文本工具
  - 批量文本行去重、按行拆分、关键词保留/删除过滤、查找替换、加前后缀、大小写转换、编码批量转换
  - 参数区按操作类型动态联动呈现

用法：
  1. 双击运行，或命令行执行：python text_tools.py
  2. 在顶部切换卡片
  3. 按卡片内提示操作
"""

import os
import sys
import csv
import io
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk
try:
    import wt_msgbox as messagebox
except ImportError:  # 独立运行时（脚本目录不在仓库根）回退原生消息框
    from tkinter import messagebox
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

# 尝试引入工程基础设施模块（高 DPI 与统一设计系统）
try:
    import wt_dpi
    _HAS_WT_DPI = True
except Exception:
    wt_dpi = None
    _HAS_WT_DPI = False

try:
    import wt_theme
    _HAS_WT_THEME = True
except Exception:
    wt_theme = None
    _HAS_WT_THEME = False

# TXT 合并/读取核心统一到 wt_txt_merge_core
import wt_txt_merge_core
import wt_ui_state


class BatchCancelled(Exception):
    """批量处理被取消（逐文件边界抛出，done=已完成文件数）（待修改清单 #1）。"""

    def __init__(self, done=0):
        super().__init__("cancelled after {} file(s)".format(done))
        self.done = done


def read_text_file(path):
    """读取文本文件内容，自动探测编码，返回 (内容, 编码)。实现统一委托核心。"""
    return wt_txt_merge_core.read_text_file(path)


# 拖拽支持：优先用 tkinterdnd2，否则用 pywin32 的 OLE 拖拽
_HAS_DND = False
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _HAS_DND = True
except Exception:  # noqa: BLE001
    pass

_HAS_OLE_DND = False
try:
    import pythoncom
    from win32com.shell import shell, shellcon
    _HAS_OLE_DND = True
except Exception:  # noqa: BLE001
    pass


# ── 本地降级调色板与设计令牌（确保脱离主工程时独立可用） ─────────────────────────
DEFAULT_PALETTE = {
    "bg": "#f8fafc",            # 窗口底色 Slate-50
    "surface": "#ffffff",       # 卡片底色
    "card": "#ffffff",
    "toolbar": "#f1f5f9",       # 浅灰条 Slate-100
    "border": "#e2e8f0",        # 分割线 Slate-200
    "border_dark": "#cbd5e1",   # 边框深色 Slate-300
    "primary": "#2563eb",       # 科技蓝 Blue-600
    "primary_hover": "#1d4ed8",
    "primary_active": "#1e40af",
    "primary_soft": "#dbeafe",  # Blue-100
    "primary_text": "#1e40af",
    "success": "#059669",       # 翡翠绿 Emerald-600
    "success_hover": "#047857",
    "success_active": "#065f46",
    "success_soft": "#d1fae5",
    "success_text": "#065f46",
    "danger": "#dc2626",        # 赤红 Red-600
    "danger_hover": "#b91c1c",
    "warning": "#d97706",       # 琥珀黄
    "warning_soft": "#fef3c7",
    "warning_text": "#92400e",
    "secondary": "#ffffff",
    "secondary_hover": "#f1f5f9",
    "secondary_active": "#e2e8f0",
    "text": "#0f172a",          # 正文 Slate-900
    "muted": "#64748b",         # 次要文字 Slate-500
}


def _get_palette():
    if _HAS_WT_THEME and hasattr(wt_theme, "get_palette"):
        try:
            return wt_theme.get_palette()
        except Exception:
            pass
    return DEFAULT_PALETTE


def _scale_val(n):
    if _HAS_WT_DPI and hasattr(wt_dpi, "scale"):
        try:
            return wt_dpi.scale(n)
        except Exception:
            pass
    return n


def _create_badge(parent, text, tone="info", font=None):
    if _HAS_WT_THEME and hasattr(wt_theme, "create_badge"):
        try:
            return wt_theme.create_badge(parent, text=text, tone=tone, font=font)
        except Exception:
            pass

    pal = _get_palette()
    fnt = font or ("Microsoft YaHei UI", 8, "bold")
    tones = {
        "primary": {"bg": pal["primary_soft"], "fg": pal["primary_text"]},
        "success": {"bg": pal["success_soft"], "fg": pal["success_text"]},
        "warning": {"bg": pal["warning_soft"], "fg": pal["warning_text"]},
        "info": {"bg": pal["primary_soft"], "fg": pal["primary_text"]},
        "muted": {"bg": pal["toolbar"], "fg": pal["muted"]},
    }
    t = tones.get(tone, tones["muted"])
    badge = tk.Label(parent, text=text, bg=t["bg"], fg=t["fg"], font=fnt, padx=8, pady=2)

    def set_badge(new_text, new_tone="muted"):
        badge.configure(text=new_text)
        nt = tones.get(new_tone, tones["muted"])
        badge.configure(bg=nt["bg"], fg=nt["fg"])

    badge.set_badge = set_badge
    return badge


def _create_card_frame(parent, padx=12, pady=12, border=True, **kwargs):
    if _HAS_WT_THEME and hasattr(wt_theme, "create_card_frame"):
        try:
            return wt_theme.create_card_frame(parent, padx=padx, pady=pady, border=border, **kwargs)
        except Exception:
            pass

    pal = _get_palette()
    frame = tk.Frame(
        parent, bg=pal["card"], padx=padx, pady=pady,
        highlightthickness=1 if border else 0,
        highlightbackground=pal["border"] if border else pal["card"],
        **kwargs
    )
    return frame


# =====================================================================
# 卡片一：TXT 合并
# =====================================================================

class OleDropTarget:
    """基于 pywin32 的 OLE 文件拖拽目标（IDropTarget 实现，备用方案）。"""

    _com_interfaces_ = [pythoncom.IID_IDropTarget]
    _public_methods_ = ["DragEnter", "DragOver", "DragLeave", "Drop"]

    def __init__(self, hwnd, on_files):
        self._hwnd = hwnd
        self._on_files = on_files
        self._registered = False

    def register(self):
        try:
            pythoncom.RegisterDragDrop(self._hwnd, self)
            self._registered = True
            return True
        except Exception:  # noqa: BLE001
            return False

    def unregister(self):
        try:
            if self._registered:
                pythoncom.RevokeDragDrop(self._hwnd)
                self._registered = False
        except Exception:  # noqa: BLE001
            pass

    def DragEnter(self, pDataObj, grfKeyState, pt, pdwEffect):
        pdwEffect[0] = shellcon.DROPEFFECT_COPY
        return 0

    def DragOver(self, grfKeyState, pt, pdwEffect):
        pdwEffect[0] = shellcon.DROPEFFECT_COPY
        return 0

    def DragLeave(self):
        return 0

    def Drop(self, pDataObj, grfKeyState, pt, pdwEffect):
        pdwEffect[0] = shellcon.DROPEFFECT_COPY
        try:
            files = []
            try:
                data = pDataObj.GetData(shellcon.CF_HDROP)
                files = shell.DragQueryFile(data)
            except Exception:  # noqa: BLE001
                pass
            if files:
                self._on_files(files)
        except Exception:  # noqa: BLE001
            pass
        return 0


def merge_txt_files(
    file_paths,
    output_path,
    newline_between=False,
    add_headers=False,
    separator="",
    remove_empty_lines=False,
    output_encoding="utf-8-sig",
    progress_callback=None,
    cancel_event=None,
):
    """按顺序合并多个 txt 文件到输出文件，保持内容原样。

    实现统一委托 wt_txt_merge_core（待修改清单 #5）；保留本模块历史默认值
    newline_between=False（txt_merge_tool 侧为 True，两个 UI 调用均显式传参，
    默认值从不参与实际行为——此处仅为兼容外部潜在调用方）。
    progress_callback / cancel_event 透传核心（待修改清单 #2）。
    """
    return wt_txt_merge_core.merge_txt_files(
        file_paths,
        output_path,
        newline_between=newline_between,
        add_headers=add_headers,
        separator=separator,
        remove_empty_lines=remove_empty_lines,
        output_encoding=output_encoding,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
    )


class TxtMergeCard(ttk.Frame):
    """TXT 合并卡片（现代化 Slate 风格）。"""

    def __init__(self, master):
        super().__init__(master, padding=_scale_val(8))
        self.pal = _get_palette()
        self.files = []

        # ── 1. 顶部 Header 提示与状态徽标 ──
        top_box = tk.Frame(self, bg=self.pal["bg"])
        top_box.pack(fill="x", pady=(0, _scale_val(6)))

        tip_col = tk.Frame(top_box, bg=self.pal["bg"])
        tip_col.pack(side="left", fill="x", expand=True)

        tk.Label(
            tip_col,
            text="按列表顺序合并多个文本文件，保留编码与排版。支持拖拽文件/文件夹。",
            font=("Microsoft YaHei UI", 9),
            bg=self.pal["bg"],
            fg=self.pal["muted"],
            anchor="w",
        ).pack(anchor="w")

        self.badge_status = _create_badge(top_box, "就绪 · 0 个文件", tone="muted")
        self.badge_status.pack(side="right", anchor="center")

        # ── 2. 文件列表卡片 ──
        list_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        list_card.pack(fill="both", expand=True, pady=(0, _scale_val(6)))

        list_header = tk.Frame(list_card, bg=self.pal["card"])
        list_header.pack(fill="x", pady=(0, _scale_val(4)))
        tk.Label(
            list_header,
            text="待合并文件列表",
            font=("Microsoft YaHei UI", 9, "bold"),
            bg=self.pal["card"],
            fg=self.pal["text"],
        ).pack(side="left")

        self.list_tip_var = tk.StringVar(value="提示：可上下拖动或排序微调合并先后")
        tk.Label(
            list_header,
            textvariable=self.list_tip_var,
            font=("Microsoft YaHei UI", 8),
            bg=self.pal["card"],
            fg=self.pal["muted"],
        ).pack(side="right")

        box_wrap = tk.Frame(list_card, bg=self.pal["card"])
        box_wrap.pack(fill="both", expand=True)

        self.scrollbar = ttk.Scrollbar(box_wrap, orient="vertical")
        self.scrollbar.pack(side="right", fill="y")

        self.listbox = tk.Listbox(
            box_wrap,
            selectmode="extended",
            activestyle="none",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=self.pal["border"],
            highlightcolor=self.pal["primary"],
            bg="#ffffff",
            fg=self.pal["text"],
            selectbackground=self.pal["primary_soft"],
            selectforeground=self.pal["primary_text"],
            font=("Microsoft YaHei UI", 9),
            yscrollcommand=self.scrollbar.set,
        )
        self.listbox.pack(side="left", fill="both", expand=True)
        self.scrollbar.config(command=self.listbox.yview)

        # 空状态占位提示
        self.empty_label = tk.Label(
            self.listbox,
            text="📄 拖拽 TXT 文件/文件夹到此处\n或点击下方「添加文件」按钮",
            bg="#ffffff",
            fg=self.pal["muted"],
            font=("Microsoft YaHei UI", 9),
            justify="center",
        )
        self.empty_label.place(relx=0.5, rely=0.5, anchor="center")

        # ── 3. 操作按钮条 ──
        btn_frame = tk.Frame(list_card, bg=self.pal["card"])
        btn_frame.pack(fill="x", pady=(6, 0))
        ttk.Button(btn_frame, text="添加文件", command=self.add_files).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="添加文件夹", command=self.add_folder).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="移除选中", command=self.remove_selected).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="清空列表", command=self.clear_list).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="上移", command=lambda: self.move(-1)).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="下移", command=lambda: self.move(1)).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="按文件名排序", command=self.sort_by_name).pack(side="left", padx=2)

        # ── 4. 选项与参数卡片 ──
        opt_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        opt_card.pack(fill="x", pady=(0, _scale_val(6)))

        # 衔接方式
        opt_frame = tk.Frame(opt_card, bg=self.pal["card"])
        opt_frame.pack(fill="x", pady=2)
        tk.Label(
            opt_frame,
            text="文件之间衔接方式：",
            bg=self.pal["card"],
            fg=self.pal["text"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        self.join_var = tk.StringVar(value="direct")
        ttk.Radiobutton(opt_frame, text="直接接在末尾", variable=self.join_var, value="direct").pack(side="left", padx=4)
        ttk.Radiobutton(opt_frame, text="新起一行再接", variable=self.join_var, value="newline").pack(side="left", padx=4)

        # 高级选项
        adv_frame = tk.Frame(opt_card, bg=self.pal["card"])
        adv_frame.pack(fill="x", pady=2)
        self.header_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(adv_frame, text="文件名作为章节标题", variable=self.header_var).pack(side="left", padx=4)
        self.empty_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(adv_frame, text="去重空行", variable=self.empty_var).pack(side="left", padx=4)

        # 分隔符
        sep_frame = tk.Frame(opt_card, bg=self.pal["card"])
        sep_frame.pack(fill="x", pady=2)
        tk.Label(
            sep_frame,
            text="自定义分隔符（留空则不插入）：",
            bg=self.pal["card"],
            fg=self.pal["text"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        self.sep_var = tk.StringVar(value="")
        ttk.Entry(sep_frame, textvariable=self.sep_var, width=24).pack(side="left", padx=4)

        # 输出编码
        enc_frame = tk.Frame(opt_card, bg=self.pal["card"])
        enc_frame.pack(fill="x", pady=2)
        tk.Label(
            enc_frame,
            text="输出编码：",
            bg=self.pal["card"],
            fg=self.pal["text"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        self.enc_var = tk.StringVar(value="utf-8-sig")
        for enc, label in [("utf-8-sig", "UTF-8(带BOM)"), ("utf-8", "UTF-8"), ("gbk", "GBK")]:
            ttk.Radiobutton(enc_frame, text=label, variable=self.enc_var, value=enc).pack(side="left", padx=4)

        # ── 5. 合并操作与状态栏 ──
        merge_frame = tk.Frame(self, bg=self.pal["bg"])
        merge_frame.pack(fill="x", pady=(4, 0))
        self.btn_merge = ttk.Button(merge_frame, text="合并为单个 txt", command=self.merge)
        self.btn_merge.pack(side="left", padx=2)

        self.status = ttk.Label(self, text="", foreground="#333333")
        self.status.pack(fill="x", pady=(2, 0))

        # 拖拽支持初始化
        self._ole_drop = None
        if _HAS_DND:
            try:
                self.listbox.drop_target_register(DND_FILES)
                self.listbox.dnd_bind("<<Drop>>", self.on_drop)
            except Exception:
                pass
        elif _HAS_OLE_DND:
            try:
                top_id = self.winfo_toplevel().winfo_id()
                self._ole_drop = OleDropTarget(top_id, self._append_paths)
                if not self._ole_drop.register():
                    self._ole_drop = None
            except Exception:
                self._ole_drop = None

    # ---- 文件操作 ----
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择文本文件",
            filetypes=[("文本文件", "*.txt *.wnd *.log"), ("全部", "*.*")],
        )
        if paths:
            self._append_paths(paths)

    def add_folder(self):
        folder = filedialog.askdirectory(title="选择包含 txt 的文件夹")
        if not folder:
            return
        paths = []
        try:
            for name in sorted(os.listdir(folder)):
                p = os.path.join(folder, name)
                if os.path.isfile(p) and p.lower().endswith((".txt", ".wnd", ".log")):
                    paths.append(p)
        except OSError as exc:
            messagebox.showerror("读取文件夹失败", "{}\n\n{}".format(folder, exc))
            return
        if not paths:
            messagebox.showinfo("提示", "该文件夹内没有找到文本文件。")
            return
        self._append_paths(paths)

    def on_drop(self, event):
        raw = event.data
        try:
            paths = self.winfo_toplevel().tk.splitlist(raw)
        except Exception:
            paths = [raw]
        self._append_paths(paths)

    def _append_paths(self, paths):
        added = 0

        def _clean(p):
            text = str(p or "").strip()
            if len(text) >= 2 and text.startswith("{") and text.endswith("}"):
                text = text[1:-1].strip()
            return text

        for p in paths:
            clean_p = _clean(p)
            if os.path.isfile(clean_p) and clean_p not in self.files:
                self.files.append(clean_p)
                added += 1
            elif os.path.isdir(clean_p):
                try:
                    for name in sorted(os.listdir(clean_p)):
                        sub = os.path.join(clean_p, name)
                        if os.path.isfile(sub) and sub.lower().endswith((".txt", ".wnd", ".log")) and sub not in self.files:
                            self.files.append(sub)
                            added += 1
                except Exception:
                    pass
        self.refresh_list()
        if added > 0:
            self.status.config(text=f"已成功追加 {added} 个文本文件")

    def remove_selected(self):
        sel = list(self.listbox.curselection())
        if not sel:
            return
        for idx in reversed(sel):
            del self.files[idx]
        self.refresh_list()
        if hasattr(self, "status") and hasattr(self.status, "config"):
            self.status.config(text=f"已移除所选文件，剩余 {len(self.files)} 个")

    def clear_list(self):
        if not self.files:
            return
        if not messagebox.askyesno(
            "确认清空", "确定清空列表中的 {} 个文件吗？".format(len(self.files))
        ):
            return
        self.files = []
        self.refresh_list()

    def move(self, direction):
        sel = list(self.listbox.curselection())
        if not sel:
            return
        idx = sel[0]
        new_idx = idx + direction
        if new_idx < 0 or new_idx >= len(self.files):
            return
        self.files[idx], self.files[new_idx] = self.files[new_idx], self.files[idx]
        self.refresh_list()
        self.listbox.selection_set(new_idx)
        self.listbox.see(new_idx)

    def sort_by_name(self):
        if not self.files:
            return
        self.files.sort(key=lambda p: os.path.basename(p).lower())
        self.refresh_list()
        self.status.config(text="已按文件名 A-Z 重新排序")

    def refresh_list(self):
        self.listbox.delete(0, tk.END)
        total_size = 0
        for p in self.files:
            try:
                sz = os.path.getsize(p)
                total_size += sz
                sz_str = f"{sz / 1024:.1f} KB" if sz < 1024 * 1024 else f"{sz / (1024 * 1024):.2f} MB"
            except Exception:
                sz_str = ""
            name = os.path.basename(p)
            self.listbox.insert(tk.END, f"{name}    ({sz_str})" if sz_str else name)

        count = len(self.files)
        if count == 0:
            self.empty_label.place(relx=0.5, rely=0.5, anchor="center")
            if hasattr(self, "badge_status") and hasattr(self.badge_status, "set_badge"):
                self.badge_status.set_badge("就绪 · 0 个文件", "muted")
        else:
            self.empty_label.place_forget()
            size_mb = total_size / (1024 * 1024)
            size_summary = f"{size_mb:.2f} MB" if size_mb >= 0.1 else f"{total_size / 1024:.1f} KB"
            if hasattr(self, "badge_status") and hasattr(self.badge_status, "set_badge"):
                self.badge_status.set_badge(f"已就绪 · {count} 个文件 ({size_summary})", "success")

    # ---------- 合并 ----------
    def merge(self):
        # 运行中再次点击 = 请求取消
        thread = getattr(self, "_merge_thread", None)
        if thread is not None and thread.is_alive():
            self._merge_cancel.set()
            self.status.config(text="正在取消合并（等待当前文件完成）...")
            return

        if not self.files:
            messagebox.showwarning("提示", "请先添加要合并的文本文件。")
            return
        output = filedialog.asksaveasfilename(
            title="保存合并后的文件",
            defaultextension=".txt",
            filetypes=[("文本文件", "*.txt")],
            initialfile="merged.txt",
        )
        if not output:
            return

        options = dict(
            newline_between=self.join_var.get() == "newline",
            add_headers=self.header_var.get(),
            separator=self.sep_var.get().strip(),
            remove_empty_lines=self.empty_var.get(),
            output_encoding=self.enc_var.get(),
        )
        paths = list(self.files)
        total = len(paths)
        self._merge_cancel = threading.Event()
        self._merge_events = queue.Queue()
        self._merge_btn_text_backup = self.btn_merge.cget("text")
        self.btn_merge.configure(text="⨂ 取消合并")
        self.status.config(text="正在合并...")

        def _progress(done, total_count):
            self._merge_events.put(
                lambda d=done, t=total_count: self.status.config(
                    text=f"正在合并... {d}/{t}"))

        def _worker():
            try:
                count, total_chars = merge_txt_files(
                    paths, output,
                    progress_callback=_progress,
                    cancel_event=self._merge_cancel, **options)
            except wt_txt_merge_core.MergeCancelled as exc:
                done = exc.done
                self._merge_events.put(lambda d=done, t=total: self._merge_finish(
                    output, cancelled=True, done=d, total=t))
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                self._merge_events.put(lambda m=msg: self._merge_finish(output, error=m))
            else:
                self._merge_events.put(lambda c=count, tc=total_chars: self._merge_finish(
                    output, count=c, total_chars=tc))

        self._merge_thread = threading.Thread(target=_worker, daemon=True)
        self._merge_thread.start()
        self.after(80, self._drain_merge_events)

    def _drain_merge_events(self):
        while True:
            try:
                fn = self._merge_events.get_nowait()
            except queue.Empty:
                break
            fn()
        thread = getattr(self, "_merge_thread", None)
        if (thread is not None and thread.is_alive()) or not self._merge_events.empty():
            self.after(80, self._drain_merge_events)

    def _merge_finish(self, output, count=0, total_chars=0, cancelled=False,
                      done=0, total=None, error=None):
        self.btn_merge.configure(text=self._merge_btn_text_backup)
        if error is not None:
            messagebox.showerror("合并失败", f"发生错误：\n{error}")
            self.status.config(text=f"合并失败: {error}")
            return
        if cancelled:
            total = total if total else len(self.files)
            self.status.config(
                text=f"已取消（完成 {done}/{total}）——输出未写入，原文件保持原样")
            messagebox.showinfo(
                "已取消",
                f"合并已取消，完成 {done}/{total} 个文件。\n"
                f"输出未写入：目标文件保持原样。")
            return
        messagebox.showinfo("完成", f"已合并 {count} 个文件，共 {total_chars} 个字符。\n输出文件：\n{output}")
        self.status.config(text=f"合并完成：{output}")


# =====================================================================
# 卡片二：CSV 转换
# =====================================================================

def read_csv_content(path):
    """鲁棒读取 CSV 文件内容，返回 (编码, 分隔符, 字符串列表)。"""
    with open(path, "rb") as f:
        raw = f.read()
    raw_no_nul = raw.replace(b"\x00", b"")
    encodings = ["utf-8-sig", "utf-8", "gbk", "gb18030", "utf-16-le", "utf-16-be", "latin-1", "cp1252", "big5"]
    text = None
    used_enc = "utf-8"
    for enc in encodings:
        try:
            text = raw_no_nul.decode(enc)
            used_enc = enc
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        text = raw_no_nul.decode("utf-8", errors="replace")
        used_enc = "utf-8 (replace)"
    delim = ","
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=[",", ";", "\t", "|"])
        delim = dialect.delimiter
    except Exception:  # noqa: BLE001
        pass
    return used_enc, delim, text


def read_csv_rows(path, skip_header=False):
    """读取 CSV 内容，返回行列表（每行是单元格值列表）。

    skip_header=True 时跳过第一行（用于单工作表合并时只保留第一个文件的表头）。
    """
    _, delim, text = read_csv_content(path)
    rows = []
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    for r, row in enumerate(reader, start=1):
        if skip_header and r == 1:
            continue
        rows.append(list(row))
    return rows


def convert_csv_to_sheet(ws, path, skip_header=False):
    """把单个 CSV 内容写入给定工作表 ws，返回写入行数。"""
    rows = read_csv_rows(path, skip_header=skip_header)
    for r, row in enumerate(rows, start=1):
        for c, value in enumerate(row, start=1):
            ws.cell(row=r, column=c, value=value)
    max_col = ws.max_column
    for c in range(1, max_col + 1):
        letter = get_column_letter(c)
        width = 10
        for cell in ws[letter]:
            if cell.value is not None:
                width = max(width, min(len(str(cell.value)) + 2, 60))
        ws.column_dimensions[letter].width = width
    return len(rows)


def safe_sheet_name(name, used):
    """生成合法且不重复的工作表名(<=31 字符)。"""
    base = name[:31]
    candidate = base
    i = 1
    while candidate in used:
        suffix = f"_{i}"
        candidate = base[: 31 - len(suffix)] + suffix
        i += 1
    used.add(candidate)
    return candidate


def csv_to_txt(path, out_path, output_encoding="utf-8-sig"):
    """把单个 CSV 转为 TXT（保留原始文本内容，仅去除 NUL 空字节）。"""
    _, _, text = read_csv_content(path)
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write(text)
    return len(text.splitlines())


class CsvConvertCard(ttk.Frame):
    """CSV 转换卡片（转 XLSX / 转 TXT，现代化 Slate 风格）。"""

    def __init__(self, master):
        super().__init__(master, padding=_scale_val(8))
        self.pal = _get_palette()
        self.csv_files = []
        self.out_dir = ""

        # ── 1. 顶部 Header 提示与状态徽标 ──
        top_box = tk.Frame(self, bg=self.pal["bg"])
        top_box.pack(fill="x", pady=(0, _scale_val(6)))

        tip_col = tk.Frame(top_box, bg=self.pal["bg"])
        tip_col.pack(side="left", fill="x", expand=True)

        tk.Label(
            tip_col,
            text="批量将 CSV 文件转换为 Excel(XLSX) 或 TXT 文本，支持单/多工作表合并与自动编码识别。",
            font=("Microsoft YaHei UI", 9),
            bg=self.pal["bg"],
            fg=self.pal["muted"],
            anchor="w",
        ).pack(anchor="w")

        self.badge_csv_count = _create_badge(top_box, "未选择文件", tone="muted")
        self.badge_csv_count.pack(side="right", anchor="center")

        # ── 2. 文件与输出目录卡片 ──
        io_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        io_card.pack(fill="x", pady=(0, _scale_val(6)))

        # 文件选择
        frm = tk.Frame(io_card, bg=self.pal["card"])
        frm.pack(fill="x", pady=2)
        tk.Label(frm, text="CSV 文件 / 文件夹：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_files = tk.StringVar(value="未选择")
        ttk.Label(frm, textvariable=self.var_files, foreground="blue").pack(side="left", padx=6)
        ttk.Button(frm, text="选择文件", command=self.pick_files).pack(side="left", padx=2)
        ttk.Button(frm, text="选择文件夹", command=self.pick_folder).pack(side="left", padx=2)

        # 输出目录
        frm2 = tk.Frame(io_card, bg=self.pal["card"])
        frm2.pack(fill="x", pady=(4, 2))
        tk.Label(frm2, text="输出目录：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_out = tk.StringVar(value="与源文件同目录")
        ttk.Label(frm2, textvariable=self.var_out, foreground="blue").pack(side="left", padx=6)
        ttk.Button(frm2, text="选择输出目录", command=self.pick_out).pack(side="left", padx=2)

        # ── 3. 转换选项卡片 ──
        opt_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        opt_card.pack(fill="x", pady=(0, _scale_val(6)))

        # 转换类型
        frm3 = tk.Frame(opt_card, bg=self.pal["card"])
        frm3.pack(fill="x", pady=2)
        tk.Label(frm3, text="转换类型：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.conv_var = tk.StringVar(value="xlsx")
        ttk.Radiobutton(frm3, text="转 XLSX", variable=self.conv_var, value="xlsx").pack(side="left", padx=4)
        ttk.Radiobutton(frm3, text="转 TXT", variable=self.conv_var, value="txt").pack(side="left", padx=4)

        # 合并选项（仅 XLSX 有效）
        frm_merge = tk.Frame(opt_card, bg=self.pal["card"])
        frm_merge.pack(fill="x", pady=2)
        tk.Label(frm_merge, text="XLSX 输出方式：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.merge_var = tk.StringVar(value="single")
        self._merge_rb_list = []
        for value, label in (("single", "每个文件单独一个工作簿"), ("multi", "合并为多工作表"), ("one", "合并为单工作表")):
            rb = ttk.Radiobutton(frm_merge, text=label, variable=self.merge_var, value=value)
            rb.pack(side="left", padx=4)
            self._merge_rb_list.append(rb)

        # 单工作表合并选项
        self.merge_single_header = tk.BooleanVar(value=True)
        self.merge_header_chk = ttk.Checkbutton(
            opt_card, text="合并为单工作表时仅保留第一个文件的表头", variable=self.merge_single_header
        )
        self.merge_header_chk.pack(fill="x", pady=2)

        # 输出编码（仅 TXT 有效）
        frm4 = tk.Frame(opt_card, bg=self.pal["card"])
        frm4.pack(fill="x", pady=2)
        tk.Label(frm4, text="TXT 输出编码：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.txt_enc_var = tk.StringVar(value="utf-8-sig")
        self._txt_enc_rb_list = []
        for enc, label in [("utf-8-sig", "UTF-8(带BOM)"), ("utf-8", "UTF-8"), ("gbk", "GBK")]:
            rb = ttk.Radiobutton(frm4, text=label, variable=self.txt_enc_var, value=enc)
            rb.pack(side="left", padx=4)
            self._txt_enc_rb_list.append(rb)

        # ── 4. 执行控制与日志卡片 ──
        log_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        log_card.pack(fill="both", expand=True)

        frm5 = tk.Frame(log_card, bg=self.pal["card"])
        frm5.pack(fill="x", pady=(0, 4))
        self.btn_run = ttk.Button(frm5, text="开始转换", command=self.run)
        self.btn_run.pack(side="left", padx=2)

        # 进度条
        self.progress = ttk.Progressbar(log_card, mode="determinate")
        self.progress.pack(fill="x", pady=4)

        # 日志区
        self.log_text = tk.Text(log_card, height=10, state="disabled", font=("Consolas", 9), relief=tk.FLAT, bd=0, highlightthickness=1, highlightbackground=self.pal["border"])
        self.log_text.pack(fill="both", expand=True, pady=4)

        # 参数联动：转换类型/合并方式变化时自动禁用无关参数
        self.conv_var.trace_add("write", lambda *a: self._sync_option_states())
        self.merge_var.trace_add("write", lambda *a: self._sync_option_states())
        self._sync_option_states()

    def _sync_option_states(self):
        is_xlsx = self.conv_var.get() == "xlsx"
        for rb in getattr(self, "_merge_rb_list", []):
            rb.config(state="normal" if is_xlsx else "disabled")
        state_header = "normal" if (is_xlsx and self.merge_var.get() == "one") else "disabled"
        try:
            self.merge_header_chk.config(state=state_header)
        except Exception:
            pass
        for rb in getattr(self, "_txt_enc_rb_list", []):
            rb.config(state="disabled" if is_xlsx else "normal")

    def log(self, msg):
        if threading.current_thread() is threading.main_thread():
            self._log_direct(msg)
        else:
            self._events.put(lambda m=msg: self._log_direct(m))

    def _log_direct(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        try:
            total_lines = int(self.log_text.index("end-1c").split(".")[0])
            if total_lines > 500:
                self.log_text.delete("1.0", "{}.0".format(total_lines - 500 + 1))
        except Exception:
            pass
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self.update_idletasks()

    def pick_files(self):
        files = filedialog.askopenfilenames(
            title="选择 CSV 文件", filetypes=[("CSV 文件", "*.csv"), ("全部", "*.*")]
        )
        if files:
            self.csv_files = list(files)
            count = len(self.csv_files)
            self.var_files.set(f"已选 {count} 个文件")
            if hasattr(self, "badge_csv_count") and hasattr(self.badge_csv_count, "set_badge"):
                self.badge_csv_count.set_badge(f"已选 {count} 个 CSV", "success")

    def pick_folder(self):
        folder = filedialog.askdirectory(title="选择包含 CSV 的文件夹")
        if not folder:
            return
        try:
            self.csv_files = [
                os.path.join(folder, f)
                for f in os.listdir(folder)
                if f.lower().endswith(".csv")
            ]
        except OSError as exc:
            messagebox.showerror("读取文件夹失败", "{}\n\n{}".format(folder, exc))
            return
        count = len(self.csv_files)
        self.var_files.set(f"文件夹: {folder} ({count} 个 CSV)")
        if hasattr(self, "badge_csv_count") and hasattr(self.badge_csv_count, "set_badge"):
            self.badge_csv_count.set_badge(f"已选 {count} 个 CSV", "success")

    def pick_out(self):
        d = filedialog.askdirectory(title="选择输出目录")
        if d:
            self.out_dir = d
            self.var_out.set(d)

    def _confirm_overwrite(self, dst):
        if not os.path.exists(dst):
            return True
        policy = getattr(self, "_overwrite_policy", "skip")
        if policy == "skip":
            return False
        if policy == "ask":
            return dst in getattr(self, "_overwrite_allow", set())
        return True

    def _collect_output_targets(self, out_dir):
        conv = self.conv_var.get()
        targets = []
        if conv == "xlsx":
            merge_mode = self.merge_var.get()
            if merge_mode == "single":
                for src in self.csv_files:
                    name = os.path.splitext(os.path.basename(src))[0]
                    targets.append(os.path.join(out_dir, name + ".xlsx"))
            elif merge_mode == "multi":
                targets.append(os.path.join(out_dir, "merged.xlsx"))
            else:
                targets.append(os.path.join(out_dir, "merged_single.xlsx"))
        else:
            for src in self.csv_files:
                name = os.path.splitext(os.path.basename(src))[0]
                targets.append(os.path.join(out_dir, name + ".txt"))
        return targets

    def _ask_overwrite_policy_dialog(self, conflicts):
        choice = {"value": None}
        dialog = tk.Toplevel(self)
        dialog.title("同名输出文件")
        dialog.resizable(False, False)
        tk.Label(
            dialog,
            text="检测到 {} 个同名输出文件：\n\n{}".format(
                len(conflicts), "\n".join(conflicts[:8]) + ("\n..." if len(conflicts) > 8 else "")),
            justify="left",
            wraplength=420,
        ).pack(padx=16, pady=(14, 8))

        def _set(value):
            choice["value"] = value
            dialog.destroy()

        buttons = tk.Frame(dialog)
        buttons.pack(pady=(0, 6))
        tk.Button(buttons, text="全部覆盖", width=10, command=lambda: _set("overwrite")).pack(side="left", padx=4)
        tk.Button(buttons, text="全部跳过", width=10, command=lambda: _set("skip")).pack(side="left", padx=4)
        tk.Button(buttons, text="逐个确认", width=10, command=lambda: _set("ask")).pack(side="left", padx=4)
        tk.Button(dialog, text="取消本次转换", command=lambda: _set(None)).pack(pady=(0, 12))
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        self.winfo_toplevel().wait_window(dialog)
        return choice["value"]

    def _resolve_overwrite_policy(self, conflicts):
        if not conflicts:
            return "overwrite", set()
        choice = self._ask_overwrite_policy_dialog(conflicts)
        if choice is None:
            return None, set()
        if choice == "ask":
            allow = set()
            for dst in conflicts:
                if messagebox.askyesno("覆盖确认", "{}\n\n是否覆盖该文件？".format(dst)):
                    allow.add(dst)
            return "ask", allow
        return choice, set()

    def run(self):
        thread = getattr(self, "_run_thread", None)
        if thread is not None and thread.is_alive():
            self._cancel_event.set()
            self.log("正在取消（等待当前文件完成）...")
            return

        if not self.csv_files:
            messagebox.showwarning("提示", "请先选择 CSV 文件或文件夹。")
            return
        out_dir = self.out_dir or os.path.dirname(self.csv_files[0]) or "."
        os.makedirs(out_dir, exist_ok=True)

        expected = self._collect_output_targets(out_dir)
        conflicts = [dst for dst in expected if os.path.exists(dst)]
        policy, allow_set = self._resolve_overwrite_policy(conflicts)
        if policy is None:
            self.log("已取消：未开始转换。")
            return
        self._overwrite_policy = policy
        self._overwrite_allow = allow_set

        self.btn_run.configure(text="⨂ 取消转换")
        self.progress["value"] = 0
        self.log("开始处理...")

        conv = self.conv_var.get()
        merge_mode = self.merge_var.get()
        txt_enc = self.txt_enc_var.get()
        files = list(self.csv_files)
        total = len(files)

        self._cancel_event = threading.Event()
        self._events = queue.Queue()
        self._batch_failed = 0

        def progress(cur, total_count):
            self._events.put(lambda c=cur, t=total_count: self._update_progress(c, t))

        def _worker():
            try:
                if conv == "xlsx":
                    if merge_mode == "single":
                        self._build_single_xlsx(out_dir, progress, files)
                    elif merge_mode == "multi":
                        self._build_merged_multi_sheet(out_dir, progress, files)
                    else:
                        self._build_merged_single_sheet(
                            out_dir, progress, files,
                            only_first_header=self.merge_single_header.get())
                else:
                    self._build_txt(out_dir, progress, files, enc=txt_enc)
            except BatchCancelled as exc:
                done = exc.done
                self._events.put(lambda d=done, t=total: self._finish(cancelled=True, done=d, total=t))
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                self._events.put(lambda m=msg: self._finish(error=m))
            else:
                self._events.put(lambda: self._finish(total=total))

        self._run_thread = threading.Thread(target=_worker, daemon=True)
        self._run_thread.start()
        self.after(80, self._drain_events)

    def _drain_events(self):
        while True:
            try:
                fn = self._events.get_nowait()
            except queue.Empty:
                break
            fn()
        thread = getattr(self, "_run_thread", None)
        if (thread is not None and thread.is_alive()) or not self._events.empty():
            self.after(80, self._drain_events)

    def _update_progress(self, cur, total):
        self.progress["maximum"] = total
        self.progress["value"] = cur

    def _finish(self, cancelled=False, done=0, total=0, error=None):
        self.btn_run.configure(text="开始转换", state="normal")
        if error is not None:
            self.log(f"发生错误: {error}")
            messagebox.showerror("错误", error)
            return
        failed = getattr(self, "_batch_failed", 0)
        if cancelled:
            self.log(f"已取消：完成 {done}/{total}，失败 {failed}。")
            messagebox.showwarning(
                "已取消", f"已取消转换：完成 {done}/{total}，失败 {failed}。")
            return
        if failed == 0:
            self.log("全部处理完成。")
            messagebox.showinfo("完成", "转换完成！")
        elif failed < total:
            self.log(f"处理结束：成功 {total - failed}/{total}，失败 {failed}。")
            messagebox.showwarning(
                "部分失败", f"处理结束：成功 {total - failed} 个，失败 {failed} 个，详见日志。"
            )
        else:
            self.log(f"处理失败：全部 {total} 个文件均失败。")
            messagebox.showerror("转换失败", f"全部 {total} 个文件均转换失败，详见日志。")

    def _build_single_xlsx(self, out_dir, progress, files):
        total = len(files)
        for idx, src in enumerate(files, start=1):
            if self._cancel_event.is_set():
                raise BatchCancelled(done=idx - 1)
            try:
                name = os.path.splitext(os.path.basename(src))[0]
                dst = os.path.join(out_dir, name + ".xlsx")
                if not self._confirm_overwrite(dst):
                    self.log(f"[跳过] 已存在同名文件: {os.path.basename(dst)}")
                else:
                    wb = Workbook()
                    ws = wb.active
                    ws.title = "Sheet1"
                    rows = convert_csv_to_sheet(ws, src)
                    wb.save(dst)
                    self.log(f"[成功] {os.path.basename(src)} -> {os.path.basename(dst)} ({rows} 行)")
            except Exception as e:  # noqa: BLE001
                self._batch_failed = getattr(self, "_batch_failed", 0) + 1
                self.log(f"[失败] {os.path.basename(src)} 错误: {e}")
            progress(idx, total)

    def _build_merged_multi_sheet(self, out_dir, progress, files):
        wb = Workbook()
        wb.remove(wb.active)
        used = set()
        total = len(files)
        for idx, src in enumerate(files, start=1):
            if self._cancel_event.is_set():
                raise BatchCancelled(done=idx - 1)
            try:
                name = safe_sheet_name(os.path.splitext(os.path.basename(src))[0], used)
                ws = wb.create_sheet(title=name)
                rows = convert_csv_to_sheet(ws, src)
                self.log(f"[成功] {os.path.basename(src)} -> 工作表[{name}] ({rows} 行)")
            except Exception as e:  # noqa: BLE001
                self._batch_failed = getattr(self, "_batch_failed", 0) + 1
                self.log(f"[失败] {os.path.basename(src)} 错误: {e}")
            progress(idx, total)
        if wb.sheetnames:
            dst = os.path.join(out_dir, "merged.xlsx")
            if self._confirm_overwrite(dst):
                wb.save(dst)
                self.log(f"已合并保存到 {dst}")
            else:
                self.log(f"[跳过] 已存在同名文件: {dst}")
        else:
            self.log("没有可转换的文件。")

    def _build_merged_single_sheet(self, out_dir, progress, files, only_first_header=False):
        wb = Workbook()
        ws = wb.active
        ws.title = "合并数据"
        total = len(files)
        current_row = 1
        for idx, src in enumerate(files, start=1):
            if self._cancel_event.is_set():
                raise BatchCancelled(done=idx - 1)
            try:
                skip = only_first_header and idx > 1
                rows = read_csv_rows(src, skip_header=skip)
                for row in rows:
                    for c, value in enumerate(row, start=1):
                        ws.cell(row=current_row, column=c, value=value)
                    current_row += 1
                self.log(f"[成功] {os.path.basename(src)} -> 追加 {len(rows)} 行")
            except Exception as e:  # noqa: BLE001
                self._batch_failed = getattr(self, "_batch_failed", 0) + 1
                self.log(f"[失败] {os.path.basename(src)} 错误: {e}")
            progress(idx, total)
        for c in range(1, ws.max_column + 1):
            letter = get_column_letter(c)
            width = 10
            for cell in ws[letter]:
                if cell.value is not None:
                    width = max(width, min(len(str(cell.value)) + 2, 60))
            ws.column_dimensions[letter].width = width
        if current_row > 1:
            dst = os.path.join(out_dir, "merged_single.xlsx")
            if self._confirm_overwrite(dst):
                wb.save(dst)
                self.log(f"已合并保存到 {dst}")
            else:
                self.log(f"[跳过] 已存在同名文件: {dst}")
        else:
            self.log("没有可转换的文件。")

    def _build_txt(self, out_dir, progress, files, enc="utf-8-sig"):
        total = len(files)
        for idx, src in enumerate(files, start=1):
            if self._cancel_event.is_set():
                raise BatchCancelled(done=idx - 1)
            try:
                name = os.path.splitext(os.path.basename(src))[0]
                dst = os.path.join(out_dir, name + ".txt")
                if self._confirm_overwrite(dst):
                    rows = csv_to_txt(src, dst, output_encoding=enc)
                    self.log(f"[成功] {os.path.basename(src)} -> {os.path.basename(dst)} ({rows} 行)")
                else:
                    self.log(f"[跳过] 已存在同名文件: {os.path.basename(dst)}")
            except Exception as e:  # noqa: BLE001
                self._batch_failed = getattr(self, "_batch_failed", 0) + 1
                self.log(f"[失败] {os.path.basename(src)} 错误: {e}")
            progress(idx, total)


# =====================================================================
# 卡片三：文本工具
# =====================================================================

def split_file_by_lines(path, out_dir, lines_per_file, output_encoding="utf-8-sig"):
    """按行数拆分文本文件为多个小文件，返回生成的文件列表。"""
    content, _ = read_text_file(path)
    all_lines = content.split("\n")
    base = os.path.splitext(os.path.basename(path))[0]
    created = []
    part = 1
    for i in range(0, len(all_lines), lines_per_file):
        chunk = all_lines[i:i + lines_per_file]
        dst = os.path.join(out_dir, f"{base}_part{part}.txt")
        with open(dst, "w", encoding=output_encoding, newline="") as f:
            f.write("\n".join(chunk))
        created.append(dst)
        part += 1
    return created


def dedupe_lines(path, out_path, output_encoding="utf-8-sig"):
    """按行去重，保留首次出现的行，返回 (原行数, 去重后行数)。"""
    content, _ = read_text_file(path)
    lines = content.split("\n")
    seen = set()
    unique = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            unique.append(line)
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write("\n".join(unique))
    return len(lines), len(unique)


def filter_lines(path, out_path, keyword, mode="keep", output_encoding="utf-8-sig"):
    """按关键词过滤行。mode='keep' 保留含关键词的行，mode='remove' 删除含关键词的行。"""
    content, _ = read_text_file(path)
    lines = content.split("\n")
    if mode == "keep":
        result = [line for line in lines if keyword in line]
    else:
        result = [line for line in lines if keyword not in line]
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write("\n".join(result))
    return len(lines), len(result)


def replace_keyword(path, out_path, old, new, output_encoding="utf-8-sig"):
    """全文替换关键词，返回替换次数。"""
    content, _ = read_text_file(path)
    count = content.count(old)
    content = content.replace(old, new)
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write(content)
    return count


def add_prefix_suffix(path, out_path, prefix="", suffix="", output_encoding="utf-8-sig"):
    """给每行加前缀/后缀，返回行数。"""
    content, _ = read_text_file(path)
    lines = content.split("\n")
    result = [prefix + line + suffix for line in lines]
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write("\n".join(result))
    return len(result)


def convert_case(path, out_path, mode="upper", output_encoding="utf-8-sig"):
    """大小写转换。mode: upper/lower/title。"""
    content, _ = read_text_file(path)
    if mode == "upper":
        result = content.upper()
    elif mode == "lower":
        result = content.lower()
    else:
        result = content.title()
    with open(out_path, "w", encoding=output_encoding, newline="") as f:
        f.write(result)
    return len(result.splitlines())


def convert_encoding_file(path, out_path, target_encoding="utf-8-sig"):
    """文件编码转换（自动识别源编码，转为目标编码）。"""
    content, _ = read_text_file(path)
    with open(out_path, "w", encoding=target_encoding, newline="") as f:
        f.write(content)
    return len(content.splitlines())


_PROCESS_PARAM_KEYS = (
    "split_lines",
    "filter_kw",
    "filter_mode",
    "replace_old",
    "replace_new",
    "affix_pre",
    "affix_suf",
    "case_mode",
    "enc_target",
)
_PROCESS_PARAM_DEFAULTS = {key: "" for key in _PROCESS_PARAM_KEYS}


class TextToolsCard(ttk.Frame):
    """文本工具卡片：拆分/去重/过滤/替换/前后缀/大小写/编码转换（现代化 Slate 风格）。"""

    def __init__(self, master):
        super().__init__(master, padding=_scale_val(8))
        self.pal = _get_palette()
        self.files = []
        self.out_dir = ""

        # ── 1. 顶部 Header 提示与状态徽标 ──
        top_box = tk.Frame(self, bg=self.pal["bg"])
        top_box.pack(fill="x", pady=(0, _scale_val(6)))

        tip_col = tk.Frame(top_box, bg=self.pal["bg"])
        tip_col.pack(side="left", fill="x", expand=True)

        tk.Label(
            tip_col,
            text="批量文本行级处理：去重、拆分、关键词过滤、查找替换、加前后缀、大小写与编码批量转换。",
            font=("Microsoft YaHei UI", 9),
            bg=self.pal["bg"],
            fg=self.pal["muted"],
            anchor="w",
        ).pack(anchor="w")

        self.badge_tools_count = _create_badge(top_box, "未选择文件", tone="muted")
        self.badge_tools_count.pack(side="right", anchor="center")

        # ── 2. 文件与输出目录卡片 ──
        io_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        io_card.pack(fill="x", pady=(0, _scale_val(6)))

        frm = tk.Frame(io_card, bg=self.pal["card"])
        frm.pack(fill="x", pady=2)
        tk.Label(frm, text="文本文件：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_files = tk.StringVar(value="未选择")
        ttk.Label(frm, textvariable=self.var_files, foreground="blue").pack(side="left", padx=6)
        ttk.Button(frm, text="选择文件", command=self.pick_files).pack(side="left", padx=2)
        ttk.Button(frm, text="选择文件夹", command=self.pick_folder).pack(side="left", padx=2)

        frm2 = tk.Frame(io_card, bg=self.pal["card"])
        frm2.pack(fill="x", pady=(4, 2))
        tk.Label(frm2, text="输出目录：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_out = tk.StringVar(value="与源文件同目录")
        ttk.Label(frm2, textvariable=self.var_out, foreground="blue").pack(side="left", padx=6)
        ttk.Button(frm2, text="选择输出目录", command=self.pick_out).pack(side="left", padx=2)

        # ── 3. 操作类型卡片 ──
        op_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        op_card.pack(fill="x", pady=(0, _scale_val(6)))

        frm3 = tk.Frame(op_card, bg=self.pal["card"])
        frm3.pack(fill="x", pady=2)
        tk.Label(frm3, text="操作类型：", bg=self.pal["card"], fg=self.pal["text"], font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.op_var = tk.StringVar(value="dedupe")
        ops = [
            ("dedupe", "按行去重"),
            ("split", "按行拆分"),
            ("filter", "关键词过滤"),
            ("replace", "关键词替换"),
            ("affix", "加前后缀"),
            ("case", "大小写转换"),
            ("encoding", "编码转换"),
        ]
        for val, label in ops:
            ttk.Radiobutton(frm3, text=label, variable=self.op_var, value=val).pack(side="left", padx=3)

        # 参数区
        self.param_frame = ttk.LabelFrame(self, text="参数设置")
        self.param_frame.pack(fill="x", pady=4)

        # 拆分行数
        self.split_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.split_frame, text="每个文件行数：").pack(side="left")
        self.split_var = tk.StringVar(value="1000")
        ttk.Entry(self.split_frame, textvariable=self.split_var, width=10).pack(side="left", padx=4)

        # 过滤模式
        self.filter_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.filter_frame, text="关键词：").pack(side="left")
        self.filter_kw = tk.StringVar(value="")
        ttk.Entry(self.filter_frame, textvariable=self.filter_kw, width=20).pack(side="left", padx=4)
        self.filter_mode = tk.StringVar(value="keep")
        ttk.Radiobutton(self.filter_frame, text="保留含关键词", variable=self.filter_mode, value="keep").pack(side="left", padx=2)
        ttk.Radiobutton(self.filter_frame, text="删除含关键词", variable=self.filter_mode, value="remove").pack(side="left", padx=2)

        # 替换
        self.replace_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.replace_frame, text="查找：").pack(side="left")
        self.replace_old = tk.StringVar(value="")
        ttk.Entry(self.replace_frame, textvariable=self.replace_old, width=15).pack(side="left", padx=4)
        ttk.Label(self.replace_frame, text="替换为：").pack(side="left")
        self.replace_new = tk.StringVar(value="")
        ttk.Entry(self.replace_frame, textvariable=self.replace_new, width=15).pack(side="left", padx=4)

        # 前后缀
        self.affix_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.affix_frame, text="前缀：").pack(side="left")
        self.affix_pre = tk.StringVar(value="")
        ttk.Entry(self.affix_frame, textvariable=self.affix_pre, width=12).pack(side="left", padx=4)
        ttk.Label(self.affix_frame, text="后缀：").pack(side="left")
        self.affix_suf = tk.StringVar(value="")
        ttk.Entry(self.affix_frame, textvariable=self.affix_suf, width=12).pack(side="left", padx=4)

        # 大小写
        self.case_frame = ttk.Frame(self.param_frame)
        self.case_mode = tk.StringVar(value="upper")
        ttk.Radiobutton(self.case_frame, text="大写", variable=self.case_mode, value="upper").pack(side="left", padx=2)
        ttk.Radiobutton(self.case_frame, text="小写", variable=self.case_mode, value="lower").pack(side="left", padx=2)
        ttk.Radiobutton(self.case_frame, text="首字母大写", variable=self.case_mode, value="title").pack(side="left", padx=2)

        # 编码转换
        self.encoding_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.encoding_frame, text="目标编码：").pack(side="left")
        self.enc_target = tk.StringVar(value="utf-8-sig")
        for enc, label in [("utf-8-sig", "UTF-8(带BOM)"), ("utf-8", "UTF-8"), ("gbk", "GBK")]:
            ttk.Radiobutton(self.encoding_frame, text=label, variable=self.enc_target, value=enc).pack(side="left", padx=4)

        # 输出编码（通用）
        self.out_enc_frame = ttk.Frame(self.param_frame)
        ttk.Label(self.out_enc_frame, text="输出编码：").pack(side="left")
        self.out_enc = tk.StringVar(value="utf-8-sig")
        for enc, label in [("utf-8-sig", "UTF-8(带BOM)"), ("utf-8", "UTF-8"), ("gbk", "GBK")]:
            ttk.Radiobutton(self.out_enc_frame, text=label, variable=self.out_enc, value=enc).pack(side="left", padx=4)

        # 默认显示去重参数
        self._show_params("dedupe")

        # ── 4. 执行控制与日志卡片 ──
        log_card = _create_card_frame(self, padx=_scale_val(10), pady=_scale_val(8))
        log_card.pack(fill="both", expand=True)

        frm5 = tk.Frame(log_card, bg=self.pal["card"])
        frm5.pack(fill="x", pady=(0, 4))
        self.btn_run = ttk.Button(frm5, text="开始处理", command=self.run)
        self.btn_run.pack(side="left", padx=2)

        self.progress = ttk.Progressbar(log_card, mode="determinate")
        self.progress.pack(fill="x", pady=4)

        self.log_text = tk.Text(log_card, height=10, state="disabled", font=("Consolas", 9), relief=tk.FLAT, bd=0, highlightthickness=1, highlightbackground=self.pal["border"])
        self.log_text.pack(fill="both", expand=True, pady=4)

        # 操作类型切换时更新参数区
        self.op_var.trace_add("write", lambda *a: self._show_params(self.op_var.get()))

    def _show_params(self, op):
        for frame in [self.split_frame, self.filter_frame, self.replace_frame,
                      self.affix_frame, self.case_frame, self.encoding_frame, self.out_enc_frame]:
            frame.pack_forget()
        if op == "split":
            self.split_frame.pack(fill="x", pady=2)
            self.out_enc_frame.pack(fill="x", pady=2)
        elif op == "filter":
            self.filter_frame.pack(fill="x", pady=2)
            self.out_enc_frame.pack(fill="x", pady=2)
        elif op == "replace":
            self.replace_frame.pack(fill="x", pady=2)
            self.out_enc_frame.pack(fill="x", pady=2)
        elif op == "affix":
            self.affix_frame.pack(fill="x", pady=2)
            self.out_enc_frame.pack(fill="x", pady=2)
        elif op == "case":
            self.case_frame.pack(fill="x", pady=2)
            self.out_enc_frame.pack(fill="x", pady=2)
        elif op == "encoding":
            self.encoding_frame.pack(fill="x", pady=2)
        elif op == "dedupe":
            self.out_enc_frame.pack(fill="x", pady=2)

    def log(self, msg):
        if threading.current_thread() is threading.main_thread():
            self._log_direct(msg)
        else:
            self._events.put(lambda m=msg: self._log_direct(m))

    def _log_direct(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        try:
            total_lines = int(self.log_text.index("end-1c").split(".")[0])
            if total_lines > 500:
                self.log_text.delete("1.0", "{}.0".format(total_lines - 500 + 1))
        except Exception:
            pass
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self.update_idletasks()

    def pick_files(self):
        files = filedialog.askopenfilenames(
            title="选择文本文件",
            filetypes=[("文本文件", "*.txt *.csv *.log *.wnd"), ("全部", "*.*")],
        )
        if files:
            self.files = list(files)
            count = len(self.files)
            self.var_files.set(f"已选 {count} 个文件")
            if hasattr(self, "badge_tools_count") and hasattr(self.badge_tools_count, "set_badge"):
                self.badge_tools_count.set_badge(f"已选 {count} 个文件", "success")

    def pick_folder(self):
        folder = filedialog.askdirectory(title="选择包含文本文件的文件夹")
        if not folder:
            return
        try:
            self.files = [
                os.path.join(folder, f)
                for f in os.listdir(folder)
                if f.lower().endswith((".txt", ".csv", ".log", ".wnd"))
            ]
        except OSError as exc:
            messagebox.showerror("读取文件夹失败", "{}\n\n{}".format(folder, exc))
            return
        count = len(self.files)
        self.var_files.set(f"文件夹: {folder} ({count} 个文件)")
        if hasattr(self, "badge_tools_count") and hasattr(self.badge_tools_count, "set_badge"):
            self.badge_tools_count.set_badge(f"已选 {count} 个文件", "success")

    def pick_out(self):
        d = filedialog.askdirectory(title="选择输出目录")
        if d:
            self.out_dir = d
            self.var_out.set(d)

    def run(self):
        thread = getattr(self, "_run_thread", None)
        if thread is not None and thread.is_alive():
            self._cancel_event.set()
            self.log("正在取消（等待当前文件完成）...")
            return

        if not self.files:
            messagebox.showwarning("提示", "请先选择文本文件。")
            return
        out_dir = self.out_dir or os.path.dirname(self.files[0]) or "."
        os.makedirs(out_dir, exist_ok=True)

        params = self._snapshot_process_params()
        op = self.op_var.get()
        enc = self.out_enc.get()
        files = list(self.files)
        total = len(files)

        self._cancel_event = threading.Event()
        self._events = queue.Queue()
        self.btn_run.configure(text="⨂ 取消处理")
        self.progress["value"] = 0
        self.log("开始处理...")

        def progress(cur, total_count):
            self._events.put(lambda c=cur, t=total_count: self._update_progress(c, t))

        def _worker():
            failed = 0
            try:
                for idx, src in enumerate(files, start=1):
                    if self._cancel_event.is_set():
                        raise BatchCancelled(done=idx - 1)
                    try:
                        self._process_one(src, out_dir, op, enc, params)
                    except Exception as e:  # noqa: BLE001
                        failed += 1
                        self.log(f"[失败] {os.path.basename(src)} 错误: {e}")
                    progress(idx, total)
            except BatchCancelled as exc:
                done = exc.done
                self._events.put(
                    lambda d=done, f=failed, t=total:
                    self._finish(cancelled=True, done=d, failed=f, total=t))
                return
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                self._events.put(lambda m=msg: self._finish(error=m))
                return
            self._events.put(lambda f=failed: self._finish(failed=f))

        self._run_thread = threading.Thread(target=_worker, daemon=True)
        self._run_thread.start()
        self.after(80, self._drain_events)

    def _drain_events(self):
        while True:
            try:
                fn = self._events.get_nowait()
            except queue.Empty:
                break
            fn()
        thread = getattr(self, "_run_thread", None)
        if (thread is not None and thread.is_alive()) or not self._events.empty():
            self.after(80, self._drain_events)

    def _update_progress(self, cur, total):
        self.progress["maximum"] = total
        self.progress["value"] = cur

    def _finish(self, cancelled=False, done=0, failed=0, total=0, error=None):
        self.btn_run.configure(text="开始处理", state="normal")
        if error is not None:
            self.log(f"发生错误: {error}")
            messagebox.showerror("错误", error)
            return
        if cancelled:
            self.log(f"已取消：完成 {done}/{total}，失败 {failed}。")
            messagebox.showwarning(
                "已取消", f"已取消处理：完成 {done}/{total}，失败 {failed}。")
            return
        if failed == 0:
            self.log("全部处理完成。")
            messagebox.showinfo("完成", "处理完成！")
        elif failed < total:
            self.log(f"处理结束：成功 {total - failed}/{total}，失败 {failed}。")
            messagebox.showwarning(
                "部分失败", f"处理结束：成功 {total - failed} 个，失败 {failed} 个，详见日志。"
            )
        else:
            self.log(f"处理失败：全部 {total} 个文件均失败。")
            messagebox.showerror("处理失败", f"全部 {total} 个文件均处理失败，详见日志。")

    def _snapshot_process_params(self):
        return dict(
            split_lines=self.split_var.get(),
            filter_kw=self.filter_kw.get(),
            filter_mode=self.filter_mode.get(),
            replace_old=self.replace_old.get(),
            replace_new=self.replace_new.get(),
            affix_pre=self.affix_pre.get(),
            affix_suf=self.affix_suf.get(),
            case_mode=self.case_mode.get(),
            enc_target=self.enc_target.get(),
        )

    def _process_one(self, src, out_dir, op, enc, params=None):
        if params is None and threading.current_thread() is threading.main_thread():
            params = self._snapshot_process_params()
        params = dict(_PROCESS_PARAM_DEFAULTS, **(params or {}))
        base = os.path.splitext(os.path.basename(src))[0]
        if op == "dedupe":
            dst = os.path.join(out_dir, base + "_去重.txt")
            orig, uniq = dedupe_lines(src, dst, output_encoding=enc)
            self.log(f"[去重] {os.path.basename(src)}: {orig} -> {uniq} 行 -> {os.path.basename(dst)}")
        elif op == "split":
            try:
                n = int(params["split_lines"])
            except ValueError:
                raise ValueError("每个文件行数必须是整数")
            if n <= 0:
                raise ValueError("每个文件行数必须是正整数")
            created = split_file_by_lines(src, out_dir, n, output_encoding=enc)
            self.log(f"[拆分] {os.path.basename(src)} -> {len(created)} 个文件")
        elif op == "filter":
            kw = params["filter_kw"]
            if not kw:
                raise ValueError("请输入过滤关键词")
            dst = os.path.join(out_dir, base + "_过滤.txt")
            mode = params["filter_mode"]
            orig, kept = filter_lines(src, dst, kw, mode=mode, output_encoding=enc)
            self.log(f"[过滤] {os.path.basename(src)}: {orig} -> {kept} 行 -> {os.path.basename(dst)}")
        elif op == "replace":
            old = params["replace_old"]
            if not old:
                raise ValueError("请输入要查找的内容")
            dst = os.path.join(out_dir, base + "_替换.txt")
            count = replace_keyword(src, dst, old, params["replace_new"], output_encoding=enc)
            self.log(f"[替换] {os.path.basename(src)}: 替换 {count} 处 -> {os.path.basename(dst)}")
        elif op == "affix":
            dst = os.path.join(out_dir, base + "_加前后缀.txt")
            rows = add_prefix_suffix(
                src, dst, params["affix_pre"], params["affix_suf"], output_encoding=enc)
            self.log(f"[前后缀] {os.path.basename(src)}: 处理 {rows} 行 -> {os.path.basename(dst)}")
        elif op == "case":
            dst = os.path.join(out_dir, base + "_大小写.txt")
            rows = convert_case(src, dst, params["case_mode"], output_encoding=enc)
            self.log(f"[大小写] {os.path.basename(src)}: 处理 {rows} 行 -> {os.path.basename(dst)}")
        elif op == "encoding":
            dst = os.path.join(out_dir, base + "_转码.txt")
            rows = convert_encoding_file(src, dst, target_encoding=params["enc_target"])
            self.log(f"[编码转换] {os.path.basename(src)} -> {os.path.basename(dst)} ({rows} 行)")


# =====================================================================
# 主窗口
# =====================================================================

class App:
    """文本与数据处理工作台主应用。"""
    UI_STATE_KEY = "text_tools"

    def __init__(self, root):
        self.root = root
        pal = _get_palette()
        self.root.title("文本与数据处理工作台（TXT 合并 / CSV 转换 / 文本清洗）")
        self.root.configure(bg=pal["bg"])

        if _HAS_WT_DPI and hasattr(wt_dpi, "geometry"):
            wt_dpi.geometry(self.root, 840, 720)
            self.root.minsize(_scale_val(700), _scale_val(580))
        else:
            self.root.geometry("840x720")
            self.root.minsize(700, 580)

        # 样式定义
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=_scale_val(8), pady=_scale_val(8))

        self.txt_card = TxtMergeCard(self.notebook)
        self.csv_card = CsvConvertCard(self.notebook)
        self.tools_card = TextToolsCard(self.notebook)

        self.notebook.add(self.txt_card, text="TXT 合并")
        self.notebook.add(self.csv_card, text="CSV 转换")
        self.notebook.add(self.tools_card, text="文本工具")

    def _collect_ui_state(self):
        """窗口几何 + 各卡片选项（轻量标量；文件列表属业务数据不落盘）。"""
        state = {"geometry": wt_ui_state.capture_window_geometry(self.root)}
        state.update({
            "txt_join": self.txt_card.join_var.get(),
            "txt_headers": self.txt_card.header_var.get(),
            "txt_separator": self.txt_card.sep_var.get(),
            "txt_remove_empty": self.txt_card.empty_var.get(),
            "txt_encoding": self.txt_card.enc_var.get(),
            "csv_conv": self.csv_card.conv_var.get(),
            "csv_merge": self.csv_card.merge_var.get(),
            "csv_merged_header": self.csv_card.merge_single_header.get(),
            "csv_txt_encoding": self.csv_card.txt_enc_var.get(),
            "csv_out_dir": self.csv_card.out_dir or "",
            "tools_op": self.tools_card.op_var.get(),
            "tools_out_encoding": self.tools_card.out_enc.get(),
            "tools_split_lines": self.tools_card.split_var.get(),
            "tools_filter_kw": self.tools_card.filter_kw.get(),
            "tools_filter_mode": self.tools_card.filter_mode.get(),
            "tools_replace_old": self.tools_card.replace_old.get(),
            "tools_replace_new": self.tools_card.replace_new.get(),
            "tools_affix_pre": self.tools_card.affix_pre.get(),
            "tools_affix_suf": self.tools_card.affix_suf.get(),
            "tools_case_mode": self.tools_card.case_mode.get(),
            "tools_enc_target": self.tools_card.enc_target.get(),
            "tools_out_dir": self.tools_card.out_dir or "",
        })
        return state

    def _apply_ui_state(self, state):
        if not state:
            return

        def _set(var, key):
            if key in state:
                try:
                    var.set(state[key])
                except Exception:
                    pass

        _set(self.txt_card.join_var, "txt_join")
        _set(self.txt_card.header_var, "txt_headers")
        _set(self.txt_card.sep_var, "txt_separator")
        _set(self.txt_card.empty_var, "txt_remove_empty")
        _set(self.txt_card.enc_var, "txt_encoding")
        _set(self.csv_card.conv_var, "csv_conv")
        _set(self.csv_card.merge_var, "csv_merge")
        _set(self.csv_card.merge_single_header, "csv_merged_header")
        _set(self.csv_card.txt_enc_var, "csv_txt_encoding")
        if state.get("csv_out_dir"):
            self.csv_card.out_dir = state["csv_out_dir"]
            self.csv_card.var_out.set(state["csv_out_dir"])
        _set(self.tools_card.op_var, "tools_op")
        _set(self.tools_card.out_enc, "tools_out_encoding")
        _set(self.tools_card.split_var, "tools_split_lines")
        _set(self.tools_card.filter_kw, "tools_filter_kw")
        _set(self.tools_card.filter_mode, "tools_filter_mode")
        _set(self.tools_card.replace_old, "tools_replace_old")
        _set(self.tools_card.replace_new, "tools_replace_new")
        _set(self.tools_card.affix_pre, "tools_affix_pre")
        _set(self.tools_card.affix_suf, "tools_affix_suf")
        _set(self.tools_card.case_mode, "tools_case_mode")
        _set(self.tools_card.enc_target, "tools_enc_target")
        if state.get("tools_out_dir"):
            self.tools_card.out_dir = state["tools_out_dir"]
            self.tools_card.var_out.set(state["tools_out_dir"])
        wt_ui_state.apply_window_geometry(self.root, state.get("geometry"))

    def _on_close(self):
        try:
            wt_ui_state.save(self.UI_STATE_KEY, self._collect_ui_state())
        finally:
            self.root.destroy()


# 向后兼容别名与现代命名
TextToolsApp = App
TextDataStudioApp = App


def main():
    if _HAS_DND:
        root = TkinterDnD.Tk()
    else:
        root = tk.Tk()
    app = App(root)
    app._apply_ui_state(wt_ui_state.load(App.UI_STATE_KEY))
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
