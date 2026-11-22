# encoding: utf-8
"""段间完成门的**结构化状态**落盘（只读消费者：队列 API / 外部总控 / 人工排查）。

分工（刻意不新增第三个完成判据）：
  · 判据唯一实现者 = `mup_completion_watch`（七态）；
  · `mup_completion.CompletionGate` = 投影壳（七态 → ok/status/reason）；
  · 本模块 = **只把门的中间态与终态写成一份原子 JSON**，让 UI 之外的控制面
    （任务队列 `/api/gate`、外部总控、排障脚本）能回答三个问题：
    在等谁、等了多久、算到几成。

红线：不判据、不放行、不读 vault、不连库、不碰 Tk。写失败一律吞掉——
状态面坏了不能反过来卡住真正的业务门（判据优先级见 AGENTS/蓝图 §2.3）。

活性与作用域（消费端必读，运维口径见 docs/00-技术文档/E5 §2.1.1）：
  · `available` 只说明"本机存在可解析的状态文件"，**不说明这份状态现在有效**；
  · `state="waiting"` 靠写入方心跳刷新：门轮询期每 `progress_interval`（默认 10s）
    写一次；发送后的 cfdId 发现窗口（最长 600s）没有门回调，由 `_simple_gate_sleep`
    每 30s 补一拍。`updatedAt` 静默超过约 2 分钟（≈4 拍）即应判 unknown，不得
    当成"门还在等"（多半是 Launcher 被杀/崩溃）；
  · 只有 Launcher 本地驱动的段间门会写本文件；队列 worker
    （`WT_AUT_recorded.py`）没有门逻辑、从不写它，此时读到的是上一次本地运行
    的终态——任务是否在跑请看任务队列 `/api/tasks`，别看这里。

数据形状（字段缺省不写，读取端必须容忍缺字段）::

    {
      "state": "idle|waiting|passed|failed|cancelled",
      "stage": "cfd|comprehensive",
      "status": "waiting|completed|completed_with_gaps|failed|...",
      "target": {"cfdId": 7} | {"expectedNs": [2, 3]},
      "progress": {"percent": 42, "timePassed": "12mn 03sec", ...},
      "evidence": {"casePrefix": "...", "newResults": 3, "missingRequired": [...]},
      "elapsedSeconds": 742.0,
      "reason": "",
      "startedAt": "2026-11-10T10:00:00",
      "endedAt": null,
      "updatedAt": "2026-11-10T10:12:22",
      "source": "wt_gate_state"
    }

综合段没有百分比：`progress` 是号级 `{casesDone, casesTotal, phase, states}`，
`states` 取值 `setting|computing|completed|cancelled|failed`（判据见
`mup_completion.CompletionGate._computation_state`）。CFD 用同一套词，放在
`progress.state`（单值）。
"""
import json
import os
import tempfile
from datetime import datetime


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "logs", "gate_state.json")
DEFAULT_SOURCE = "wt_gate_state"

# ── 状态词表归一 ────────────────────────────────────────────────────────────
# 接线层有**两个面**在往 `progress.states` 里写状态词，词表不同：
#   · Vault 面 —— `mup_completion.CompletionGate._computation_state` 输出
#     `setting|computing|completed|cancelled|failed`（单值语义，CFD 放 progress.state）；
#   · DB 面   —— `mup_compute_wait` 的逐对象状态
#     `done|gaps|pending|running|unknown|failed|cancelled|bad_outputs`
#     （WT_Launcher 库面完成门原样塞进 progress.states）。
# 只认一套词表，另一面就会把**已知事实**显示成「状态未知 / 计算中」——
# 状态栏说假话比不说更坏。这里两套都认，并归一到同一组显示标签。
_STATE_LABEL_BY_RAW = {
    # Vault 面
    "setting": "设置中",
    "computing": "计算中",
    "completed": "计算完成",
    "cancelled": "已取消",
    "failed": "计算失败",
    # DB 面（mup_compute_wait 逐对象状态）
    "pending": "设置中",        # 卡/对象已建，尚未起算
    "running": "计算中",
    "done": "计算完成",
    "gaps": "计算中",           # 已执行但结果族不齐：仍在等齐套
    "unknown": "状态未知",      # 库面看不到进程信号，只能继续等
    "bad_outputs": "计算失败",  # Outputs 行数不变量被破坏（fail-closed）
}
_STATE_LABEL_ORDER = ("设置中", "计算中", "计算完成", "已取消", "计算失败", "状态未知")


def _now_iso():
    # 毫秒：门状态是 10s 级刷新的等待时间线，秒级会在快速重启时看不出换段
    return datetime.now().isoformat(timespec="milliseconds")


def default_state():
    """门状态缺省值（未跑过门 / 状态文件缺失时读取端看到的东西）。"""
    return {
        "state": "idle",
        "stage": "",
        "status": "",
        "target": {},
        "progress": {},
        "evidence": {},
        "elapsedSeconds": None,
        "reason": "",
        "startedAt": None,
        "endedAt": None,
        "updatedAt": _now_iso(),
        "source": DEFAULT_SOURCE,
    }


def load(path=None):
    """读当前门状态；文件缺失/损坏 → 缺省 idle（`available=False`）。

    `available` 只在本函数附加，不写回文件：它表达"这份状态是不是本机真跑出来的"，
    跨机部署时服务端读不到门状态文件也不会把 idle 冒充成"门在等但没进度"。
    """
    file_path = path or STATE_FILE
    try:
        with open(file_path, "r", encoding="utf-8") as file_obj:
            payload = json.load(file_obj)
        if isinstance(payload, dict):
            payload.setdefault("source", DEFAULT_SOURCE)
            payload["available"] = True
            return payload
    except Exception:
        pass
    payload = default_state()
    payload["available"] = False
    return payload


def publish(
    state=None,
    stage=None,
    status=None,
    reason=None,
    target=None,
    progress=None,
    evidence=None,
    elapsed_seconds=None,
    path=None,
):
    """原子写门状态（读-改-写合并；只覆盖显式给出的字段）。

    `target/progress/evidence` 属"快照型"字段：给了就整体替换，避免旧综合号或
    旧百分比在下一段残留。
    """
    file_path = path or STATE_FILE
    payload = load(file_path)
    payload.pop("available", None)
    now = _now_iso()
    previous_state = payload.get("state")

    if state is not None:
        state_text = str(state)
        payload["state"] = state_text
        if state_text == "waiting":
            if previous_state != "waiting":
                # 新一次等待：上一段的综合号/百分比/缺件不得残留
                payload["target"] = {}
                payload["progress"] = {}
                payload["evidence"] = {}
                payload["elapsedSeconds"] = None
                payload["reason"] = ""
                payload["status"] = ""
                payload["startedAt"] = now
            else:
                payload["startedAt"] = payload.get("startedAt") or now
            payload["endedAt"] = None
        else:
            payload["endedAt"] = now
    if stage is not None:
        payload["stage"] = str(stage)
    if status is not None:
        payload["status"] = str(status)
    if reason is not None:
        payload["reason"] = str(reason)
    for key, value in (("target", target), ("progress", progress), ("evidence", evidence)):
        if value is not None:
            payload[key] = dict(value)
    if elapsed_seconds is not None:
        try:
            payload["elapsedSeconds"] = round(float(elapsed_seconds), 1)
        except (TypeError, ValueError):
            pass

    payload["updatedAt"] = now
    payload["source"] = DEFAULT_SOURCE
    try:
        _atomic_write(file_path, payload)
    except OSError:
        # 状态面写失败不得反向卡住业务门（调用方多为门线程回调）
        payload["available"] = False
        return payload
    payload["available"] = True
    return payload


def clear(path=None):
    """回到 idle（门未在等；例如排队被清空或启动新的运行）。"""
    payload = default_state()
    payload["updatedAt"] = _now_iso()
    try:
        _atomic_write(path or STATE_FILE, payload)
    except OSError:
        payload["available"] = False
        return payload
    payload["available"] = True
    return payload


def format_gate_detail(snapshot=None):
    """只描述「在等谁、算到几成」，不含等待时长（状态栏与进度卡共用）。

    两套状态词表（Vault 面 / DB 面）都认并把认不出的词记为「状态未知」；
    没有百分比时绝不编数字。
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    stage = str(snap.get("stage") or snap.get("section") or "").strip().lower()
    target = snap.get("target") if isinstance(snap.get("target"), dict) else {}
    progress = snap.get("progress") if isinstance(snap.get("progress"), dict) else {}

    if stage == "cfd":
        state = str(progress.get("state") or "")
        states = progress.get("states")
        state_counts = {}
        if isinstance(states, dict) and states:
            # DB 面（库面完成门）只给逐对象 states，没有单值 state：
            # 由对象状态归纳出总体状态，**不编百分比**。
            state_counts = _state_label_counts(states.values())
            if not state:
                state = _aggregate_state_word(states.values())
        state_label = _STATE_LABEL_BY_RAW.get(state.strip().lower(), "计算中")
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
        total = sum(state_counts.values())
        if total:
            bits.append("完成 {}/{}".format(state_counts.get("计算完成", 0), total))
            unknown = state_counts.get("状态未知", 0)
            if unknown:
                # 认不出的词必须显式亮出来：未知不能装成“还在算”。
                bits.append("状态未知 {}".format(unknown))
        return "CFD " + state_label + ("，" + "，".join(bits) if bits else "")
    if stage == "comprehensive":
        numbers = target.get("expectedNs") or []
        try:
            numbers = [int(n) for n in numbers]
        except (TypeError, ValueError):
            numbers = []
        states = progress.get("states")
        if isinstance(states, dict) and states:
            # 两套词表都认（Vault 面 / DB 面）；认不出的词计入「状态未知」，
            # 绝不把未知说成完成，也绝不编百分比。
            counts = _state_label_counts(states.values())
            detail = "综合：" + (_state_label_text(counts) or "状态未知")
        else:
            detail = "综合计算中"
            total = progress.get("casesTotal")
            done = progress.get("casesDone")
            if isinstance(total, int) and total:
                # 旧快照没有 states：退回号级完成数（不编百分比）。
                detail = ("综合尚未起算" if progress.get("phase") == "not_started"
                          else "综合计算中")
                detail += "，完成 {}/{} 号".format(int(done or 0), total)
        if numbers:
            detail += "，综合号={}".format(",".join(str(n) for n in numbers))
        return detail
    return ""


def format_wait_hint(minutes, snapshot=None):
    """门等待期状态栏文案（纯函数，可单测；UI 每 30s 调一次）。

    `snapshot` = 门 `on_progress` 回调给的那份字典（stage/target/progress/...）。
    没有百分比时绝不编数字：只报"在等谁 + 等了多久"。
    """
    try:
        waited = max(0, int(minutes or 0))
    except (TypeError, ValueError):
        waited = 0
    text = "⏳ 完成门等待中，已等待 {} 分钟".format(waited)
    detail = format_gate_detail(snapshot)
    return text + (" · " + detail if detail else "")


def _state_label(value):
    """状态词 → 显示标签（两套词表归一）；认不出的返回空串。"""
    return _STATE_LABEL_BY_RAW.get(str(value or "").strip().lower(), "")


def _state_label_counts(values):
    """状态词序列 → {显示标签: 数量}。认不出的词计入「状态未知」（不丢弃、不编造）。"""
    counts = {}
    for value in values:
        label = _state_label(value) or "状态未知"
        counts[label] = counts.get(label, 0) + 1
    return counts


def _state_label_text(counts):
    """{显示标签: 数量} → 「设置中 1，计算中 2」；顺序固定，便于扫读。"""
    return "，".join("{} {}".format(label, counts[label])
                     for label in _STATE_LABEL_ORDER if counts.get(label))


def _aggregate_state_word(values):
    """逐对象状态 → 总体状态词（DB 面 CFD 归纳用；坏结果优先于完成）。"""
    words = {str(value or "").strip().lower() for value in values}
    if not words:
        return ""
    if words & {"failed", "bad_outputs"}:
        return "failed"
    if "cancelled" in words:
        return "cancelled"
    if words <= {"done"}:
        return "completed"
    return "computing"


def _atomic_write(file_path, payload):
    directory = os.path.dirname(file_path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix="gate_state.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
        os.replace(tmp_path, file_path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
