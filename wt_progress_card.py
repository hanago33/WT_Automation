# encoding: utf-8
"""Simple 模式的「运行/计算进度卡」：把板块进度与完成门状态翻译成人话。

数据来源（只读）：
  · 板块队列：LauncherApp 的 _simple_run_queue / _simple_run_index；
  · 计算等待：logs/gate_state.json（wt_gate_state 落盘）；
  · 运行状态：logs/run_status.json（wt_run_status 落盘）。

分工：本模块**不判据、不放行**，只做展示；判据仍在
mup_completion / mup_compute_wait，门状态由 wt_gate_state 写。
状态面坏了不能反向卡住业务门：这里所有解析异常都降级为空展示。
"""
from __future__ import annotations

import tkinter as tk
from typing import Any

try:  # 主题是可选装饰，缺失也能工作
    import wt_theme
except Exception:  # noqa: BLE001
    wt_theme = None

__all__ = [
    "format_elapsed",
    "format_gate_detail",
    "build_progress_view",
    "build_compute_view",
    "ComputeProgressCard",
]

def format_elapsed(seconds: Any) -> str:
    """秒 → 人话时长：<1h 用 mm:ss，≥1h 用「1小时02分」。非法值返回空串。"""
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total < 3600:
        return "{:02d}:{:02d}".format(total // 60, total % 60)
    hours, rest = divmod(total, 3600)
    minutes = rest // 60
    return "{}小时{:02d}分".format(hours, minutes)


def format_gate_detail(gate: dict[str, Any] | None) -> str:
    """把 gate_state 翻译成一句可读的「在等谁、算到几成」。

    终态（passed/failed/cancelled）由本模块给业务结论；计算过程的措辞
    统一走 `wt_gate_state.format_gate_detail`（两套状态词表的唯一 owner），
    避免状态栏与进度卡对同一份门状态说两种话。
    """
    if not isinstance(gate, dict):
        return ""
    state = str(gate.get("state") or "").strip().lower()
    stage = str(gate.get("stage") or "").strip().lower()
    reason = str(gate.get("reason") or "").strip()

    if state == "passed":
        return "计算完成，已放行下一板块"
    if state in ("failed", "cancelled"):
        head = "计算未通过" if state == "failed" else "计算已取消"
        return head + ("：" + reason if reason else "")
    if state not in ("waiting", "running") and not stage:
        return ""

    try:
        import wt_gate_state
        detail = wt_gate_state.format_gate_detail(gate)
        if detail:
            return detail
    except Exception:  # noqa: BLE001 —— 展示面降级，不影响业务门
        pass
    return "等待计算完成" if state in ("waiting", "running") else ""


def build_progress_view(
    *,
    section_total: int = 0,
    section_index: int = 0,
    section_title: str = "",
    running: bool = False,
    elapsed_seconds: Any = None,
    gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """合成进度卡要展示的 headline / detail / percent / tone。

    ``section_index`` 是「当前正在跑第几块」（从 1 开始）；队列推进后 Launcher
    传入的是下一块之前的已完成数，因此调用方负责把语义说清楚。这里按
    ``已完成 = max(0, index - 1)`` 计算百分比，没有 total 时 percent 为 None。
    """
    total = max(0, int(section_total or 0))
    index = max(0, int(section_index or 0))
    title = str(section_title or "").strip()

    if total:
        current = min(index, total) if running else min(max(index, 0), total)
        head = "板块 {}/{}".format(max(1, current) if running else current, total)
    else:
        head = "运行进度"
    if running and title:
        head += " · " + title
    elif not running and total and index >= total:
        head = "全部板块完成"

    detail = format_gate_detail(gate) or ("正在运行" if running else "就绪")
    elapsed = format_elapsed(elapsed_seconds)
    if running and elapsed:
        detail += "（已运行 {}）".format(elapsed)

    percent = None
    if total:
        done = max(0, index - 1) if running else index
        percent = int(round(min(done, total) * 100.0 / total))

    tone = "running" if running else "idle"
    state = str((gate or {}).get("state") or "").lower()
    if state == "failed":
        tone = "danger"
    elif state == "cancelled":
        tone = "warning"
    elif state == "passed":
        tone = "success"

    return {"headline": head, "detail": detail, "percent": percent, "tone": tone}


def build_compute_view(
    gate: dict[str, Any] | None = None,
    *,
    running: bool = False,
    fallback_title: str = "",
) -> dict[str, Any]:
    """合成「计算状态」卡的 headline / detail / percent / tone（纯函数，不碰 Tk）。

    ``gate`` 是 ``wt_gate_state.load()`` 的快照（可能 available=False 或 None）。
    这里只负责**把已有事实说清楚**：没有 gate 就不编进度，percent 一律 None。

    与 ``build_progress_view`` 的分工：那个描述「板块队列跑到第几块」，本函数描述
    「计算（CFD / 综合分析）算到哪一步」——两者复用同一个卡片控件，互不覆盖。
    """
    title = str(fallback_title or "").strip()
    snapshot = gate if isinstance(gate, dict) else None
    if snapshot is not None and snapshot.get("available") is False:
        # available=False 只说明「本机没有可解析的状态文件」，不是「门在等」。
        snapshot = None
    stage = ""
    state = ""
    if snapshot is not None:
        stage = str(snapshot.get("stage") or snapshot.get("section") or "").strip().lower()
        state = str(snapshot.get("state") or "").strip().lower()
        if state in ("", "idle") and not stage:
            # 门未在等（idle）：与「没有 gate」同义，不编进度。
            snapshot = None

    stage_label = {"cfd": "CFD", "comprehensive": "综合分析"}.get(stage, "")

    if snapshot is None or not (stage_label or state):
        head = "计算状态" + (" · " + title if title else "")
        detail = "等待计算任务…" if running else "就绪"
        return {"headline": head, "detail": detail, "percent": None, "tone": "idle"}

    head = "计算状态" + (" · " + stage_label if stage_label else
                        (" · " + title if title else ""))
    try:
        detail = format_gate_detail(snapshot)
    except Exception:  # noqa: BLE001 —— 展示面降级，不卡业务
        detail = ""
    if not detail:
        detail = "等待计算完成" if running else "就绪"
    elapsed = format_elapsed(snapshot.get("elapsedSeconds"))
    if running and elapsed:
        detail += "（已等待 {}）".format(elapsed)

    percent = None
    progress = snapshot.get("progress")
    if isinstance(progress, dict):
        raw = progress.get("percent")
        if isinstance(raw, int) and not isinstance(raw, bool):
            percent = max(0, min(100, raw))

    if state == "failed":
        tone = "danger"
    elif state == "cancelled":
        tone = "warning"
    elif state == "passed":
        tone = "success"
    else:
        tone = "running" if running else "idle"

    return {"headline": head, "detail": detail, "percent": percent, "tone": tone}


class ComputeProgressCard(tk.Frame):
    """紧凑卡片：一行标题 + 一条进度条 + 一行细节。"""

    def __init__(self, parent, theme=None, **kwargs):
        theme = theme or (getattr(wt_theme, "THEME", None) or {})
        self.theme = theme
        bg = theme.get("card", "#ffffff")
        super().__init__(parent, bg=bg, highlightthickness=1,
                         highlightbackground=theme.get("border", "#e2e8f0"),
                         **kwargs)
        self.headline_var = tk.StringVar(value="运行进度")
        self.detail_var = tk.StringVar(value="就绪")

        top = tk.Frame(self, bg=bg)
        top.pack(fill=tk.X, padx=8, pady=(4, 0))
        tk.Label(top, textvariable=self.headline_var, bg=bg,
                 fg=theme.get("primary", "#1e40af"),
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        self.percent_var = tk.StringVar(value="")
        tk.Label(top, textvariable=self.percent_var, bg=bg,
                 fg=theme.get("muted", "#64748b"),
                 font=("Consolas", 9)).pack(side=tk.RIGHT)

        from tkinter import ttk
        self.bar = ttk.Progressbar(self, mode="determinate", maximum=100,
                                   length=100)
        self.bar.pack(fill=tk.X, padx=8, pady=(2, 0))
        tk.Label(self, textvariable=self.detail_var, bg=bg,
                 fg=theme.get("text", "#0f172a"),
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(
            fill=tk.X, padx=8, pady=(2, 4))

    def update_view(self, view: dict[str, Any]) -> None:
        """主线程调用；任何异常都不向 Tk 外抛。"""
        try:
            self.headline_var.set(str(view.get("headline") or "运行进度"))
            self.detail_var.set(str(view.get("detail") or "就绪"))
            percent = view.get("percent")
            if isinstance(percent, int):
                self.bar.configure(mode="determinate")
                self.bar["value"] = max(0, min(100, percent))
                self.percent_var.set("{}%".format(percent))
            else:
                # 没有板块总数时用不确定动画会分心；保留空条与文字细节。
                self.bar.configure(mode="determinate")
                self.bar["value"] = 0
                self.percent_var.set("")
        except Exception:  # noqa: BLE001 —— 展示面坏了不卡业务
            pass
