# encoding: utf-8
"""完成门**进度投影**：CFD logout 自写进度列 → 门帧 / on_progress（第 1 项改造）。

覆盖：
  · 门帧带 logout 的 `percent/time_passed`（MUP 自写进度列）；
  · percent=100 但结果文件未齐时仍按七态判超时（进度不得放宽判定）；
  · `on_progress` 节流 + 回调异常不外抛（观察面坏了不能卡门）；
  · logout 没有 percent 时快照为 None（不编 0%）。

假 vault / 假时钟 / 临时目录：零真实 MUP、零真实盘写业务数据。
"""
import os
import sys
import tempfile

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mup_completion as m
from mup_calcul_logout_parser import CompletionState, ProgressReport


class _RecordingClock(object):
    """wall 固定（mtime 比较），monotonic 可推进（超时/节流）。"""

    def __init__(self, start=1000.0, wall=1001.0):
        self.now = float(start)
        self._wall = float(wall)

    def monotonic(self):
        return self.now

    def wall(self):
        return self._wall

    def advance(self, seconds):
        self.now += float(seconds)


def _cfd_gate(tmp, *, percent=42, status="running", time_passed="12mn 03sec",
              results=(), on_progress=None, progress_interval=0.0,
              timeout_seconds=60.0, clock=None, reader=None):
    """构造 CFD 门：logout 与结果在第一次 sleep 后同时落盘（沿用既有测试时间线）。"""
    os.makedirs(os.path.join(tmp, m.BIN_DIR), exist_ok=True)
    os.makedirs(os.path.join(tmp, m.RESULT_DIR), exist_ok=True)
    state = {m.BIN_DIR: {}, m.RESULT_DIR: {}}
    phase = {"n": 0}

    def scan(_root, subs):
        if phase["n"] >= 1:
            state[m.BIN_DIR]["CALCUL_log_out_7.xml"] = (20, 1001.0)
            for offset, name in enumerate(results):
                state[m.RESULT_DIR][name] = (40 + offset, 1001.0)
        return {sub: dict(state.get(sub, {})) for sub in (subs or [])}

    def sleeping(_seconds):
        phase["n"] += 1

    def default_reader(_path):
        return (ProgressReport(percent=percent, time_passed=time_passed,
                               convergence="0.0134", mesh="mesh-238k"),
                CompletionState(status=status))

    gate_clock = clock if clock is not None else _RecordingClock()
    gate = m.CompletionGate(
        tmp, silence_seconds=2.0, poll_interval=2.0,
        timeout_seconds=timeout_seconds,
        clock=gate_clock, scan=scan, list_procs=lambda: [], sleep=sleeping,
        logout_reader=reader or default_reader,
        on_progress=on_progress, progress_interval=progress_interval)
    return gate, gate_clock, phase


def test_cfd_frame_and_callback_carry_logout_percent():
    """第 1 项：门帧与 on_progress 都能拿到 MUP 自写的 percent/time_passed。"""
    tmp = tempfile.mkdtemp()
    seen = []
    gate, clock, _phase = _cfd_gate(tmp, results=("7_DR_0001.xml",),
                                    on_progress=seen.append)
    clock.advance(30.0)
    frame = gate.wait_cfd(7, send_wall=998.0)

    assert frame["ok"] is True, frame
    assert frame["progress"]["percent"] == 42
    assert frame["progress"]["timePassed"] == "12mn 03sec"
    assert frame["diagnostics"]["logoutStatus"] == "running"

    assert seen, "on_progress 至少要回报一次"
    first = seen[0]
    assert first["stage"] == "cfd"
    assert first["target"] == {"cfdId": 7}
    # 首轮 logout 还没落盘 ⇒ 进度为空是诚实行为；后续快照必须带上真实百分比
    assert any(s["progress"].get("percent") == 42 for s in seen), seen
    assert seen[-1]["evidence"]["newResults"] >= 0
    # CFD 与综合共用同一套状态词：没出 logout 前是 setting，终态是 completed
    states = [s["progress"].get("state") for s in seen]
    assert "setting" in states and "completed" in states, states


def test_percent_100_without_results_is_still_timeout():
    """进度=100 不得放宽七态：结果面零命中仍是 timeout（fail-closed）。"""
    tmp = tempfile.mkdtemp()
    gate, clock, _phase = _cfd_gate(tmp, percent=100, status="completed",
                                    results=(), timeout_seconds=6.0)
    original_sleep = gate.sleep

    def fast_forward(_seconds):
        original_sleep(_seconds)
        clock.advance(60.0)

    gate.sleep = fast_forward
    frame = gate.wait_cfd(7, send_wall=998.0)

    assert frame["ok"] is False
    assert frame["status"] in ("timeout", "stalled")
    assert frame["progress"]["percent"] == 100  # 进度照实透传，但不放行


def test_emit_progress_is_throttled_and_never_raises():
    """节流：2s 轮询 + 10s 间隔，30 次轮询最多 7 次回调；回调炸了不外抛。"""
    gate = m.CompletionGate("X:/vault", clock=_RecordingClock())
    calls = []
    gate.on_progress = calls.append
    gate.progress_interval = 10.0
    for _ in range(30):
        gate._emit_progress({"stage": "cfd"})
        gate.clock.advance(2.0)
    assert 1 <= len(calls) <= 7, len(calls)

    def boom(_snapshot):
        raise RuntimeError("callback exploded")

    gate.on_progress = boom
    gate._last_progress_at = None
    gate._emit_progress({"stage": "cfd"})  # 不得抛出


def test_second_cfd_does_not_inherit_previous_progress():
    """同一 gate 串行等第二个 cfdId 时，不得把上一号的 percent/logoutName 报成新号。

    真实链路（WT_Launcher CFD 段）会用一个 gate 依次 wait_cfd(ids...)：若不清快照，
    新号 logout 还没落盘的那几分钟里，状态栏与 /api/gate 会显示"cfdId=8 100%"，
    而 100% 其实来自 cfdId=7 —— 正是本次要解决的"等待期黑箱"被旧数字污染。
    """
    tmp = tempfile.mkdtemp()
    seen = []
    gate, clock, phase = _cfd_gate(tmp, results=("7_DR_0001.xml",),
                                   on_progress=seen.append, timeout_seconds=60.0)

    def keep_polling(_seconds):
        phase["n"] += 1
        clock.advance(2.0)

    gate.sleep = keep_polling
    clock.advance(30.0)
    first = gate.wait_cfd(7, send_wall=998.0)
    assert first["ok"] is True and first["progress"]["percent"] == 42

    gate.timeout_seconds = 0.0
    second = gate.wait_cfd(8, send_wall=998.0)

    assert second["ok"] is False
    assert second["progress"] is None or second["progress"] == {}, second["progress"]
    freshest = [s for s in seen if s["target"].get("cfdId") == 8]
    assert freshest, "第二号至少要回报一次进度快照（哪怕为空）"
    assert all(not s["progress"].get("percent") for s in freshest), freshest


def test_progress_snapshot_without_percent_is_none():
    """logout 没有 percent（早期版本/未起算）→ 快照 None，不编 0%。"""
    assert m.CompletionGate._progress_snapshot(ProgressReport(), "a.xml") is None
    assert m.CompletionGate._progress_snapshot(None, "a.xml") is None
