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
    "ComputeProgressCard",
]

_STATE_LABELS = {
    "setting": "设置中",
    "computing": "计算中",
    "running": "计算中",
    "completed": "计算完成",
    "completed_with_gaps": "完成（结果族有缺件）",
    "cancelled": "已取消",
    "failed": "计算失败",
    "pending": "排队/待开始",
    "waiting": "等待中",
    "idle": "空闲",
}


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


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def format_gate_detail(gate: dict[str, Any] | None) -> str:
    """把 gate_state 翻译成一句可读的「在等谁、算到几成」。"""
    if not isinstance(gate, dict):
        return ""
    state = str(gate.get("state") or "").strip().lower()
    stage = str(gate.get("stage") or "").strip().lower()
    status = str(gate.get("status") or "").strip().lower()
    reason = str(gate.get("reason") or "").strip()
    progress = gate.get("progress") if isinstance(gate.get("progress"), dict) else {}
    target = gate.get("target") if isinstance(gate.get("target"), dict) else {}

    if state == "passed":
        return "计算完成，已放行下一板块"
    if state in ("failed", "cancelled"):
        head = "计算未通过" if state == "failed" else "计算已取消"
        return head + ("：" + reason if reason else "")
    if state not in ("waiting", "running") and not stage:
        return ""

    if stage == "cfd":
        cfd_state = str(progress.get("state") or status or "waiting").lower()
        label = _STATE_LABELS.get(cfd_state, cfd_state or "等待中")
        bits = []
        cfd_id = target.get("cfdId")
        if cfd_id is not None:
            bits.append("cfdId={}".format(cfd_id))
        percent = progress.get("percent")
        if isinstance(percent, int):
            bits.append("{}%".format(percent))
        time_passed = progress.get("timePassed")
        if time_passed:
            bits.append("已跑 {}".format(time_passed))
        return "CFD " + label + ("，" + "，".join(bits) if bits else "")

    if stage == "comprehensive":
        numbers = target.get("expectedNs") or []
        states = progress.get("states")
        parts = []
        if isinstance(states, dict) and states:
            counts: dict[str, int] = {}
            for value in states.values():
                counts[str(value)] = counts.get(str(value), 0) + 1
            for key in ("setting", "computing", "completed", "cancelled", "failed"):
                if counts.get(key):
                    parts.append("{} {}".format(_STATE_LABELS.get(key, key), counts[key]))
        else:
            total = _int_or_none(progress.get("casesTotal"))
            done = _int_or_none(progress.get("casesDone"))
            if total:
                parts.append("已完成 {}/{} 号".format(done or 0, total))
        text = "综合" + ("：" + "，".join(parts) if parts else "计算中")
        try:
            nums = [str(int(n)) for n in numbers]
        except (TypeError, ValueError):
            nums = []
        if nums:
            text += "，综合号={}".format(",".join(nums))
        return text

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
