# encoding: utf-8
"""完成门**结构化状态**：落盘 + 只读端点 + 接线层终态（第 2 项改造）。

覆盖：
  · `wt_gate_state` 原子落盘 / 合并 / 新一轮重置 / 写失败不外抛；
  · 等待期文案纯函数（有百分比就带上，没有不编）；
  · Launcher 段间门：waiting → passed / failed / cancelled 终态落盘，非门板块不写；
  · `/api/gate` 只读端点（鉴权 + 跨机 available=False）。

全部假门 / 临时目录：零真实 MUP、零真实 DB、零真实盘写业务数据。
"""
import json
import os
import sys
import threading
import urllib.error
import urllib.request

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import wt_gate_state


def test_gate_state_publish_merge_and_new_wait_reset(tmp_path, monkeypatch):
    """状态文件：合并写、终态落 endedAt、新一轮等待重置 target/progress。"""
    state_file = tmp_path / "gate_state.json"
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(state_file))

    idle = wt_gate_state.load()
    assert idle["state"] == "idle" and idle["available"] is False

    wt_gate_state.publish(state="waiting", stage="cfd",
                          target={"cfdId": 7}, progress={"percent": 42},
                          evidence={"newResults": 1}, elapsed_seconds=120)
    waiting = wt_gate_state.load()
    assert waiting["available"] is True
    assert waiting["state"] == "waiting"
    assert waiting["target"] == {"cfdId": 7}
    assert waiting["progress"] == {"percent": 42}
    assert waiting["elapsedSeconds"] == 120
    started = waiting["startedAt"]
    assert started

    wt_gate_state.publish(state="waiting", progress={"percent": 60})
    again = wt_gate_state.load()
    assert again["startedAt"] == started, "同一段等待内 startedAt 不得漂移"
    assert again["progress"] == {"percent": 60}
    assert again["target"] == {"cfdId": 7}

    wt_gate_state.publish(state="passed", reason="CFD 完成门通过", elapsed_seconds=300)
    done = wt_gate_state.load()
    assert done["state"] == "passed" and done["endedAt"]
    assert done["reason"] == "CFD 完成门通过"

    wt_gate_state.publish(state="waiting", stage="comprehensive",
                          target={"expectedNs": [2, 3]})
    fresh = wt_gate_state.load()
    assert fresh["endedAt"] is None and fresh["reason"] == ""
    assert fresh["progress"] == {}, "上一段的百分比不得残留"
    assert fresh["target"] == {"expectedNs": [2, 3]}
    assert fresh["stage"] == "comprehensive"


def test_gate_state_publish_swallows_write_errors(tmp_path, monkeypatch):
    """状态面写失败（目录被占成文件）不得把异常抛给门线程。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(blocker / "x" / "gate.json"))
    payload = wt_gate_state.publish(state="waiting", stage="cfd")  # 不抛
    assert payload["available"] is False


def test_format_wait_hint_variants():
    cfd = wt_gate_state.format_wait_hint(
        12, {"stage": "cfd", "target": {"cfdId": 7},
             "progress": {"percent": 42, "timePassed": "12mn 03sec"}})
    assert "12 分钟" in cfd and "cfdId=7" in cfd and "42%" in cfd
    assert "12mn 03sec" in cfd

    cfd_no_pct = wt_gate_state.format_wait_hint(
        5, {"stage": "cfd", "target": {"cfdId": 3}, "progress": {}})
    assert "cfdId=3" in cfd_no_pct and "%" not in cfd_no_pct

    syn = wt_gate_state.format_wait_hint(
        30, {"stage": "comprehensive", "target": {"expectedNs": [2, 3]}})
    assert "综合号=2,3" in syn

    bare = wt_gate_state.format_wait_hint(3, None)
    assert bare == "⏳ 完成门等待中，已等待 3 分钟"


def _gate_app(monkeypatch, tmp_path, frame, cfd_id=7):
    """构造不初始化 Tk 的 LauncherApp，把门模块换成脚本化替身。"""
    import queue as _queue
    import types

    import mup_paths
    import WT_Launcher

    vault = tmp_path / "vault"
    (vault / "BIN").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: str(vault))
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(tmp_path / "gate_state.json"))

    class StubGate(object):
        def __init__(self, *_a, **kwargs):
            self.on_progress = kwargs.get("on_progress")

        def wait_cfd(self, cfd, send_wall=None):
            if self.on_progress:
                self.on_progress({"stage": "cfd", "status": "waiting",
                                  "target": {"cfdId": cfd},
                                  "progress": {"percent": 42},
                                  "evidence": {"newResults": 1},
                                  "elapsedSeconds": 90})
            return dict(frame)

    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: types.SimpleNamespace(CompletionGate=StubGate),
                        raising=False)

    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = _queue.Queue()
    app._simple_gate_cancel = False
    app._simple_gate_cfd_result_channels = lambda _ctx: ("", None)
    app._simple_wait_new_cfd_ids = (
        lambda _root, _baseline, _send_wall, _count: [cfd_id])
    return app


def test_gate_wait_section_publishes_waiting_then_passed(tmp_path, monkeypatch):
    """第 2 项：门线程的中间态与终态都落盘（/api/gate 的数据来源）。"""
    app = _gate_app(monkeypatch, tmp_path,
                    {"ok": True, "status": "completed", "reason": "logout 新鲜"})
    ok, reason = app._simple_gate_wait_section(
        "cfd", {"launch_wall": 1.0, "bin_baseline": {}})

    assert ok is True and "通过" in reason
    state = wt_gate_state.load()
    assert state["state"] == "passed"
    assert state["stage"] == "cfd"
    assert state["progress"] == {"percent": 42}
    assert state["target"] == {"cfdId": 7}
    assert state["endedAt"]


def test_gate_wait_section_publishes_failed_on_no_go(tmp_path, monkeypatch):
    """门不过 → 状态文件写 failed + 原因（外部控制面据此停线，而不是干等）。"""
    app = _gate_app(monkeypatch, tmp_path,
                    {"ok": False, "status": "timeout", "reason": "结果登记未齐套"})
    ok, reason = app._simple_gate_wait_section(
        "cfd", {"launch_wall": 1.0, "bin_baseline": {}})

    assert ok is False and "未通过" in reason
    state = wt_gate_state.load()
    assert state["state"] == "failed"
    assert "结果登记未齐套" in state["reason"]


def test_gate_wait_section_skips_non_gate_sections(tmp_path, monkeypatch):
    """非门板块（terrain 等）不写门状态：不能让外部把普通板块当成"在等计算"。"""
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(tmp_path / "gate_state.json"))
    import WT_Launcher

    app = object.__new__(WT_Launcher.LauncherApp)
    ok, reason = app._simple_gate_wait_section("terrain", {})
    assert ok is True and reason == ""
    assert wt_gate_state.load()["available"] is False


def test_gate_wait_hint_uses_progress_snapshot(tmp_path, monkeypatch):
    """状态栏文案：快照里有百分比就带上，没有就退回旧文案。"""
    import WT_Launcher

    app = object.__new__(WT_Launcher.LauncherApp)
    app._simple_gate_progress_snapshot = {
        "stage": "cfd", "target": {"cfdId": 7},
        "progress": {"percent": 42, "timePassed": "12mn 03sec"}}
    hint = app._simple_gate_wait_hint(12)
    assert "cfdId=7" in hint and "42%" in hint

    app._simple_gate_progress_snapshot = {}
    assert app._simple_gate_wait_hint(3) == "⏳ 完成门等待中，已等待 3 分钟"


def test_gate_wait_section_publishes_cancelled(tmp_path, monkeypatch):
    """「停止排队」打断门等待 → 状态写 cancelled，且异常照原样上抛给调度层。"""
    app = _gate_app(monkeypatch, tmp_path, {"ok": True, "status": "completed"})
    import WT_Launcher

    def _cancel(*_args, **_kwargs):
        raise WT_Launcher._SimpleGateCancelled()

    app._simple_wait_new_cfd_ids = _cancel

    with pytest.raises(WT_Launcher._SimpleGateCancelled):
        app._simple_gate_wait_section("cfd", {"launch_wall": 1.0, "bin_baseline": {}})

    state = wt_gate_state.load()
    assert state["state"] == "cancelled"
    assert "停止排队" in state["reason"]


TOKEN = "gate-token"


def _start_server(tmp_path):
    import wt_task_server

    server = wt_task_server.create_server(
        "127.0.0.1", 0, auth_token=TOKEN,
        queue_db=str(tmp_path / "queue.db"),
        task_log_dir=str(tmp_path / "tasks"),
        report_dir=str(tmp_path / "reports"),
        server_log_path=str(tmp_path / "server.log"),
        worker_launcher=lambda *a, **k: (None, None),
    )
    server._scheduler_stop.set()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _get(base_url, path, token=None):
    request = urllib.request.Request(base_url + path)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_api_gate_returns_persisted_state(tmp_path, monkeypatch):
    """/api/gate：只读回吐门状态（含进度百分比）。"""
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(tmp_path / "gate_state.json"))
    wt_gate_state.publish(state="waiting", stage="cfd", target={"cfdId": 7},
                          progress={"percent": 42}, elapsed_seconds=90)

    server, thread = _start_server(tmp_path)
    try:
        base_url = "http://127.0.0.1:{}".format(server.server_address[1])
        status, payload = _get(base_url, "/api/gate", token=TOKEN)
        assert status == 200
        gate = payload["gate"]
        assert gate["available"] is True
        assert gate["state"] == "waiting"
        assert gate["progress"]["percent"] == 42
        assert gate["target"] == {"cfdId": 7}
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_api_gate_requires_auth_and_reports_unavailable(tmp_path, monkeypatch):
    """无令牌 401；状态文件缺失 → available=False（不把 idle 冒充成等待）。"""
    monkeypatch.setattr(wt_gate_state, "STATE_FILE", str(tmp_path / "missing.json"))
    server, thread = _start_server(tmp_path)
    try:
        base_url = "http://127.0.0.1:{}".format(server.server_address[1])
        status, _payload = _get(base_url, "/api/gate")
        assert status == 401

        status, payload = _get(base_url, "/api/gate", token=TOKEN)
        assert status == 200
        assert payload["gate"]["available"] is False
        assert payload["gate"]["state"] == "idle"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
