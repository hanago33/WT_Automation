# encoding: utf-8
"""P0-1/P0-2/P0-4 接线自检：Simple 段间完成门 + 失败即停 + 覆盖审计硬失败。

三个接线用例对应任务要求的三条：
  1. CFD 门未完成 → 不推进下一板块（abort）；
  2. 综合门未完成 → 不推进；且期望综合号集合按 paramTable 行数生成并传给门；
  3. 门 fail-closed → abort 并打印门诊断（不是静默继续）。

另加一条 P0-4：覆盖审计 0 命中 / 项目参数键缺失 → 拒绝启动的诊断文本。

全部用假进程 / 假门 / 假报告路径：不连 MUP、不启动子进程、不读真实运行报告。
真实判据逻辑（mup_completion.CompletionGate）由 tests/test_mup_completion.py 覆盖。
"""
import os
import queue
import sys
import tempfile
import time

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mup_paths
import WT_Launcher


class FakeProc(object):
    def __init__(self, returncode):
        self.returncode = returncode

    def poll(self):
        return self.returncode


class FakeRoot(object):
    """记录 root.after 调度；调用 after 即视为「推进到下一板块」。"""

    def __init__(self):
        self.calls = []

    def after(self, _delay, callback):
        self.calls.append(callback)
        return "after-1"


class StubGate(object):
    """脚本化完成门：返回预置帧并记录构造/入参（判据本身由 test_mup_completion 覆盖）。

    构造签名必须与真实 `mup_completion.CompletionGate` 同步：2026-11-05 §7-① 给它加了
    结果登记双通道（`case_prefix` / `result_probe`），替身漏收参数会让门在接线层抛
    TypeError、被「段间判定异常」吞掉，测试只会看到「门静默没跑」。
    """

    frames = {}
    instances = []

    def __init__(self, vault_root, timeout_seconds=None, sleep=None,
                 case_prefix=None, result_probe=None,
                 on_progress=None, progress_interval=None):
        self.vault_root = vault_root
        self.timeout_seconds = timeout_seconds
        self.sleep = sleep
        self.gate_case_prefix = case_prefix
        self.gate_result_probe = result_probe
        self.gate_on_progress = on_progress
        self.gate_progress_interval = progress_interval
        self.cfd_ids = []
        self.site = None
        self.expected_ns = None
        self.send_wall = None
        StubGate.instances.append(self)

    def wait_cfd(self, cfd_id, send_wall=None):
        self.cfd_ids.append(cfd_id)
        self.send_wall = send_wall
        return dict(StubGate.frames["cfd"])

    def wait_comprehensive(self, site, send_wall=None, expected_ns=None,
                           case_prefix=None, site_label=None):
        self.site = site
        self.site_label = site_label
        self.case_prefix = case_prefix
        self.expected_ns = list(expected_ns or [])
        self.send_wall = send_wall
        return dict(StubGate.frames["comprehensive"])


def _make_app(section_key, gate_ctx, returncode=0, queue_keys=None):
    """构造一个不初始化 Tk 的 LauncherApp 实例（object.__new__：只用方法，不建界面）。"""
    app = object.__new__(WT_Launcher.LauncherApp)
    app.process = FakeProc(returncode)
    app._simple_run_queue = list(queue_keys or [section_key])
    app._simple_gate_cancel = False
    app.output_queue = queue.Queue()
    app.root = FakeRoot()
    app.started = []          # 记录推进（root.after 回调）
    app.aborted = []          # 记录 aborted 原因
    app._post_ui = lambda callback: callback()
    app._simple_abort_queue = lambda reason: app.aborted.append(reason)
    app._simple_gate_sleep = lambda _seconds: None
    app.section_key = section_key
    app.gate_ctx = gate_ctx
    return app


def _run_wait(app, ctx):
    """走真实的 _simple_wait_for_next（含退出码/报告/门判定）。"""
    WT_Launcher.LauncherApp._simple_wait_for_next(
        app, 1, 1, "测试板块", 30.0,
        section_key=app.section_key, gate_ctx=ctx)


def _captured_logs(app):
    lines = []
    while not app.output_queue.empty():
        kind, payload = app.output_queue.get_nowait()
        if kind == "log":
            lines.append("{0}|{1}".format(payload[1], payload[0]))
    return lines


def _fresh_vault(tmpdir, logout_ids=()):
    vault = os.path.join(tmpdir, "local_fake_guid")
    os.makedirs(os.path.join(vault, "BIN"), exist_ok=True)
    os.makedirs(os.path.join(vault, "SYNTHESIS_FILES"), exist_ok=True)
    os.makedirs(os.path.join(vault, "RESULT_FILES"), exist_ok=True)
    for cfd_id in logout_ids:
        with open(os.path.join(vault, "BIN", "CALCUL_log_out_%s.xml" % cfd_id),
                  "w", encoding="utf-8") as fh:
            fh.write("<calc/>")
    return vault


def test_cfd_gate_incomplete_does_not_advance(monkeypatch, tmp_path):
    """CFD 门未完成 → abort，且不调度下一板块。"""
    vault = _fresh_vault(str(tmp_path), logout_ids=(7,))
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    StubGate.instances = []
    StubGate.frames = {"cfd": {"ok": False, "status": "timeout",
                               "reason": "CFD 超时未完成：进程存在=True 消失=0轮"}}
    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: _stub_completion(), raising=False)

    import time as _time
    ctx = {"section": "cfd", "site": "", "expected_ns": [], "bin_baseline": {},
           "launch_wall": _time.time() - 30.0, "build_error": ""}
    app = _make_app("cfd", ctx)
    _run_wait(app, ctx)

    assert len(StubGate.instances) == 1
    assert StubGate.instances[0].cfd_ids == [7], "应以发送后新发现的 cfdId 过门"
    gate = StubGate.instances[0]
    assert gate.gate_case_prefix is None, "站点/Case 身份未解析时不得凭空造结果前缀"
    assert gate.gate_result_probe is None, "没有 Case GUID 就不连库（探针缺席，不是返回 False）"
    assert app.aborted and "CFD" in app.aborted[0]
    assert app.aborted[0].startswith("测试板块 未完成")
    assert app.root.calls == [], "门未通过时不得推进下一板块"


def test_comprehensive_gate_incomplete_does_not_advance(monkeypatch, tmp_path):
    """综合门未完成 → 不推进；期望综合号集合由 paramTable 行数生成（4 行 → [1..4]）。

    另钉死 §5.5-b-7 接线：发送前解析 `case_prefix` 并同时传 site / prefix / label；
    本用例的假 vault 里没有 `{site}_` 文件也没有 GUID 产物，故解析落到 unresolved，
    `case_prefix` 与站点名同值（门据此 fail-closed，不会静默改口径）。
    """
    vault = _fresh_vault(str(tmp_path))
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    # 不 spawn 真实 sqlcmd：身份解析只走 vault 目录启发
    monkeypatch.setattr(WT_Launcher.LauncherApp, "_simple_query_case_guid",
                        lambda _self, _site: "", raising=True)
    StubGate.instances = []
    StubGate.frames = {"comprehensive": {
        "ok": False, "status": "timeout",
        "reason": "综合超时未完成，期望综合号=[1, 2, 3, 4] 缺失=2:.wrp"}}
    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: _stub_completion(), raising=False)

    param_table = tmp_path / "param_table.json"
    param_table.write_text(
        '[{"synthesisName":"综合1","wohler":"1"},'
        '{"synthesisName":"","wohler":"4"},'
        '{"synthesisName":"","wohler":"10"},'
        '{"synthesisName":"","wohler":"1"}]', encoding="utf-8")
    flow = tmp_path / "flow.json"
    flow.write_text('{"paramTable": "param_table.json", "steps": []}', encoding="utf-8")

    work_dir = tmp_path / "YunNanSite"
    work_dir.mkdir()
    app = _make_app("comprehensive", None)
    app.project_work_dir = str(work_dir)
    ctx = WT_Launcher.LauncherApp._simple_gate_build_context(app, "comprehensive", str(flow))
    assert ctx["site"] == "YunNanSite"
    assert ctx["site_label"] == "YunNanSite"
    assert ctx["case_prefix"] == "YunNanSite"
    assert ctx["case_source"] == "unresolved"
    assert ctx["expected_ns"] == [1, 2, 3, 4]

    _run_wait(app, ctx)

    gate = StubGate.instances[0]
    assert gate.site == "YunNanSite"
    assert gate.case_prefix == "YunNanSite", "产物前缀必须传进门（§5.5-b-7）"
    assert gate.site_label == "YunNanSite"
    assert gate.expected_ns == [1, 2, 3, 4], "期望综合号集合必须来自 paramTable 行数"
    assert app.aborted and "综合" in app.aborted[0]
    assert app.root.calls == []
    logs = "\n".join(_captured_logs(app))
    assert "产物前缀" in logs, "日志须同时打印站点与产物前缀，便于现场对账"


def test_gate_fail_closed_aborts_with_diagnostic(monkeypatch, tmp_path):
    """门 fail-closed（进程枚举失败）→ abort，并把门的诊断原样打出来。"""
    vault = _fresh_vault(str(tmp_path), logout_ids=(11,))
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    StubGate.instances = []
    StubGate.frames = {"cfd": {"ok": False, "status": "fail-closed",
                               "reason": "DASSolver 进程枚举失败，无法判消失"}}
    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: _stub_completion(), raising=False)

    import time as _time
    ctx = {"section": "cfd", "site": "", "expected_ns": [], "bin_baseline": {},
           "launch_wall": _time.time() - 30.0, "build_error": ""}
    app = _make_app("cfd", ctx)
    _run_wait(app, ctx)

    logs = "\n".join(_captured_logs(app))
    assert "fail-closed" in logs, "门诊断必须打印出来（不得静默）"
    assert "进程枚举失败" in logs
    assert app.aborted and "fail-closed" in app.aborted[0]
    assert app.root.calls == []


# ── §7-① CFD 结果登记双通道接线（文件面 Case 前缀 + DB 面 9 族指纹）───────────────
#
# 真实 `RESULT_FILES` 前缀是 `Cases.Id`，门里第三条判据过去只认 `{cfdId}_` 数字前缀
# ⇒ named 模式零命中、永不 completed。这里钉死接线层的三种落点：解析得出 → 双通道都给门；
# 库读不到 → 只留文件面（unknown ≠ 拦阻）；身份解析不出 → 两通道都不给（退回旧行为）。
# 探针 SQL 形状与判据本身由 tests/test_cfd_result_families.py 覆盖，这里不连库。

CASE_GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"


def _probe_result(ok, complete_count=0, message=""):
    """只读探针的返回形状（mup_weather_import.ImportResult）。"""
    import mup_weather_import as mw
    return mw.ImportResult(
        ok, mw.ImportCode.OK if ok else mw.ImportCode.DB_GUARD, message,
        data={"case_id": CASE_GUID, "complete_count": complete_count})


def _stub_probe(monkeypatch, results):
    """替身 mup_cfd_import.probe_case_result_families：按脚本依次返回并记账（不连库）。"""
    import mup_cfd_import
    calls = []

    def _fake(db, case_id):
        calls.append((db, case_id))
        index = min(len(calls) - 1, len(results) - 1)
        return results[index]

    monkeypatch.setattr(mup_cfd_import, "probe_case_result_families", _fake)
    return calls


def _cfd_ctx(**extra):
    import time as _time
    ctx = {"section": "cfd", "site": "", "expected_ns": [], "bin_baseline": {},
           "launch_wall": _time.time() - 30.0, "build_error": ""}
    ctx.update(extra)
    return ctx


def test_cfd_gate_gets_case_prefix_and_throttled_probe(monkeypatch, tmp_path):
    """Case GUID 已知 → 门拿到真实前缀 + 探针；探针按「齐套 CFD 数比基线多」判 True，读盘节流。"""
    vault = _fresh_vault(str(tmp_path), logout_ids=(7,))
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    calls = _stub_probe(monkeypatch, [
        _probe_result(True, 0),      # 发送后基线：0 个 CFD 齐套
        _probe_result(True, 1),      # 轮询：出现 1 个齐套 → True
    ])
    StubGate.instances = []
    StubGate.frames = {"cfd": {"ok": True, "status": "completed", "reason": "stub 通过"}}
    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: _stub_completion(), raising=False)

    ctx = _cfd_ctx(case_prefix=CASE_GUID)
    app = _make_app("cfd", ctx)
    _run_wait(app, ctx)

    gate = StubGate.instances[0]
    assert gate.gate_case_prefix == CASE_GUID, "结果登记文件面必须按 Cases.Id 前缀收窄"
    assert callable(gate.gate_result_probe), "DB 面 9 族指纹探针必须接进门"
    assert calls and calls[0][1] == CASE_GUID, "基线必须在发送前落账（探针按 Case 归因）"
    assert gate.gate_result_probe(7) is True, "齐套数超过基线 → 结果登记成立"
    assert gate.gate_result_probe(7) is None, "60s 读节流内不得再问库（返回 None = 本轮不表态）"
    logs = "\n".join(_captured_logs(app))
    assert "结果登记基线" in logs and "双通道" in logs


def test_cfd_probe_unknown_is_not_false(monkeypatch):
    """探针读失败 = unknown（None），绝不折算成 False（否则把「读不到」报成「没算完」）。"""
    calls = _stub_probe(monkeypatch, [
        _probe_result(True, 0),
        _probe_result(False, 0, message="sqlcmd 不可用"),
    ])
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()
    ctx = _cfd_ctx(case_prefix=CASE_GUID)
    case_prefix, probe = app._simple_gate_cfd_result_channels(ctx)
    assert case_prefix == CASE_GUID and callable(probe)
    assert probe(7) is None, "本轮读不到指纹 → 不表态，交给文件面"
    assert len(calls) == 2, "基线 + 一次轮询，不得多余往返"
    logs = "\n".join(_captured_logs(app))
    assert "sqlcmd 不可用" in logs, "探针失败原因必须原样可见（不得静默）"


def test_cfd_probe_baseline_unreadable_keeps_file_channel_only(monkeypatch):
    """基线就问不出来 → 不注入探针（不新增拦阻），但保留文件面 Case 前缀。"""
    _stub_probe(monkeypatch, [_probe_result(False, 0, message="库不可达")])
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()
    case_prefix, probe = app._simple_gate_cfd_result_channels(_cfd_ctx(case_prefix=CASE_GUID))
    assert case_prefix == CASE_GUID
    assert probe is None, "判不了基线就不要装探针；文件面通道不受影响"
    assert "库不可达" in "\n".join(_captured_logs(app))


def test_cfd_result_channels_degrade_without_identity(monkeypatch):
    """身份解析不出 / 前缀不是 GUID → 两通道都退回，且绝不为此敲库。"""
    calls = _stub_probe(monkeypatch, [_probe_result(True, 9)])
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()

    # 站点为空：连解析都不该发生
    assert app._simple_gate_cfd_result_channels(_cfd_ctx()) == ("", None)

    # 非 GUID 前缀（例如 vault 启发落到人类站点名）：可疑串不得当 Case 去查库
    plain = app._simple_gate_cfd_result_channels(
        _cfd_ctx(case_prefix="YunNanSite", site="YunNanSite"))
    assert plain == ("", None)

    # 身份解析抛异常：只降级 + 留痕，不改判据
    def _boom(_self, _site):
        raise RuntimeError("LocalDB 不可用")

    monkeypatch.setattr(WT_Launcher.LauncherApp, "_simple_resolve_case_identity", _boom)
    app2 = object.__new__(WT_Launcher.LauncherApp)
    app2.output_queue = queue.Queue()
    got = app2._simple_gate_cfd_result_channels(_cfd_ctx(site="YunNanSite"))
    assert got == ("", None)
    assert "LocalDB 不可用" in "\n".join(_captured_logs(app2))
    assert calls == [], "降级路径一律不得触发只读探针"


def test_cfd_gate_channel_wiring_never_relaxes_the_gate(monkeypatch, tmp_path):
    """双通道只是补归因：门判不过（ok=False）时依旧 abort，不因为探针存在而放行。"""
    vault = _fresh_vault(str(tmp_path), logout_ids=(7,))
    monkeypatch.setattr(mup_paths, "vault_root", lambda *_a, **_k: vault)
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    _stub_probe(monkeypatch, [_probe_result(True, 3)])
    StubGate.instances = []
    StubGate.frames = {"cfd": {"ok": False, "status": "timeout",
                               "reason": "结果登记未齐套（9 族指纹未到）"}}
    monkeypatch.setattr(WT_Launcher, "_completion_gate_module",
                        lambda: _stub_completion(), raising=False)

    ctx = _cfd_ctx(case_prefix=CASE_GUID)
    app = _make_app("cfd", ctx)
    _run_wait(app, ctx)

    assert len(StubGate.instances) == 1
    assert app.root.calls == [], "双通道不得放宽闸门"
    assert app.aborted and "结果登记未齐套" in app.aborted[0]
    assert "结果登记未齐套" in "\n".join(_captured_logs(app))


def test_section_exit_code_failure_aborts_queue(monkeypatch, tmp_path):
    """P0-2：非门板块（如 terrain）子进程退出码非 0 → 立即 abort，不推进。"""
    monkeypatch.setattr(WT_Launcher, "LAST_RUN_REPORT_FILE",
                        str(tmp_path / "no_such_report.json"))
    app = _make_app("terrain", None, returncode=1)
    _run_wait(app, None)

    assert app.aborted and "退出码 1" in app.aborted[0]
    assert app.root.calls == []


def test_override_audit_hard_fail_reasons():
    """P0-4：覆盖 0 命中 / 关键项目参数键缺失 → 返回拒绝启动诊断。"""
    app = object.__new__(WT_Launcher.LauncherApp)
    ok_rc = {"projectName": "P", "terrainName": "T", "projectionAbbrev": "CGCS2000_43"}
    clean = {WT_Launcher.wt_project_workdir_parser.OVERRIDE_AUDIT_KEY:
             {"zero_hit": [], "hits": {}, "required": []}}
    assert app._override_audit_problem(clean, ok_rc) == ""

    zero_hit = {WT_Launcher.wt_project_workdir_parser.OVERRIDE_AUDIT_KEY:
                {"zero_hit": ["C:\\old\\mast-tim.txt"], "hits": {}, "required": []}}
    problem = app._override_audit_problem(zero_hit, ok_rc)
    assert "0 命中" in problem and "mast-tim.txt" in problem

    missing = app._override_audit_problem(clean, {"projectName": "P"})
    assert "terrainName" in missing and "projectionAbbrev" in missing


def _stub_completion():
    """用脚本化门替身替换 mup_completion 模块（只替换门类，保留真实匹配器）。"""
    import mup_completion
    import types
    stub = types.SimpleNamespace(
        CompletionGate=StubGate,
        DEFAULT_CLOCK_GRACE=mup_completion.DEFAULT_CLOCK_GRACE,
        parse_logout_id=mup_completion.parse_logout_id,
    )
    return stub


def test_cfd_id_discovery_uses_cancellable_gate_sleep(tmp_path):
    """发现窗口必须走 _simple_gate_sleep：裸 time.sleep 会吞掉「停止排队」最长 600s，
    也刷不出等待文案（2026-11-10 复核 P2 收尾）。

    旧实现下本用例会走完 0.05s 截止窗口返回 []，断言失败而不是挂住 600s。
    """
    vault = str(tmp_path / "vault")
    os.makedirs(os.path.join(vault, "BIN"))
    app = object.__new__(WT_Launcher.LauncherApp)
    app._simple_gate_cancel = False
    app._GATE_ID_DISCOVERY_SECONDS = 0.05

    def _stop(_seconds):
        raise WT_Launcher._SimpleGateCancelled()

    app._simple_gate_sleep = _stop
    with pytest.raises(WT_Launcher._SimpleGateCancelled):
        app._simple_wait_new_cfd_ids(vault, {}, time.time(), 1)


# ── P1-10：LocalDB 只读查询收归 mup_sql + 失败原因通道 ──
# 原因词表：sqlcmd_missing / sql_config_error / timeout / exit_code（+ 调用方契约不变）。

_MUP_SQL_ENV_KEYS = ("MUP_SQLCMD", "MUP_SQL_USER", "MUP_SQL_PASSWORD_FILE",
                     "MUP_LOCALDB_SERVER", "MUP_LOCALDB_NAME", "MUP_SQL_BACKEND")

_CASE_GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"


def _clear_mup_sql_env(monkeypatch):
    for name in _MUP_SQL_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)


def _fake_sqlcmd_file(tmp_path):
    """假 sqlcmd 可执行文件：mup_sql.sqlcmd_path() 只要求 is_file()，不执行。"""
    exe = tmp_path / "fake_sqlcmd.exe"
    exe.write_text("", encoding="utf-8")
    return str(exe)


class _FakeProcResult(object):
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _capture_run(monkeypatch, returncode=0, stdout="", stderr=""):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        # mup_sql.run_sql 按字节解控制台输出（UTF-8→GB18030），替身也交字节。
        return _FakeProcResult(
            returncode,
            stdout.encode("utf-8") if isinstance(stdout, str) else stdout,
            stderr.encode("utf-8") if isinstance(stderr, str) else stderr)

    monkeypatch.setattr(WT_Launcher.subprocess, "run", fake_run)
    return captured


def test_simple_run_db_query_uses_mup_sql_env_overrides(monkeypatch, tmp_path):
    """MUP_LOCALDB_SERVER / MUP_LOCALDB_NAME / MUP_SQLCMD 覆盖后，argv 使用覆盖值。"""
    _clear_mup_sql_env(monkeypatch)
    fake_exe = _fake_sqlcmd_file(tmp_path)
    monkeypatch.setenv("MUP_SQLCMD", fake_exe)
    monkeypatch.setenv("MUP_LOCALDB_SERVER", "10.1.2.3,1433")
    monkeypatch.setenv("MUP_LOCALDB_NAME", "OtherDb")
    captured = _capture_run(monkeypatch, stdout="guid-1\n")

    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")

    assert (stdout, error) == ("guid-1", ""), "run_sql 契约：去首尾空白后原样返回"
    cmd = captured["cmd"]
    assert cmd[0] == fake_exe, "可执行文件必须来自 mup_sql.sqlcmd_path()"
    assert cmd[cmd.index("-S") + 1] == "10.1.2.3,1433"
    assert cmd[cmd.index("-d") + 1] == "OtherDb"
    assert "-W" in cmd and "-b" in cmd and cmd[cmd.index("-s") + 1] == "|"
    assert captured["kwargs"]["input"] == b"SET LOCK_TIMEOUT 30000;\nSELECT 1;", \
        "SQL 走 stdin（不再拼 -Q，避免超长命令行）；批次前统一带会话锁等待上限"
    assert "env" in captured["kwargs"], "子进程必须显式传 env"


def test_simple_run_db_query_uses_dotnet_backend_without_sqlcmd(monkeypatch):
    """内网无 sqlcmd：MUP_SQL_BACKEND=dotnet 走 PowerShell + .NET SqlClient。"""
    _clear_mup_sql_env(monkeypatch)
    monkeypatch.setenv("MUP_SQL_BACKEND", "dotnet")
    monkeypatch.setattr(WT_Launcher.mup_sql, "sqlcmd_path",
                        lambda: pytest.fail("dotnet 后端不得解析 sqlcmd"))
    captured = _capture_run(monkeypatch, stdout="1\n")

    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")

    assert (stdout, error) == ("1", "")
    cmd = captured["cmd"]
    assert cmd[0].lower().endswith(("powershell.exe", "powershell"))
    assert "-File" in cmd and cmd[cmd.index("-File") + 1].endswith("sqlclient_exec.ps1")
    assert cmd[cmd.index("-Database") + 1] == "MUPLocalDb"


def test_simple_query_config_error_keeps_contract_and_logs_once(monkeypatch, tmp_path):
    """MUP_SQLCMD 指向不存在文件：两个查询返回契约不变（""/None），
    原因经 _simple_gate_log 记一次；重复探测不刷屏。"""
    _clear_mup_sql_env(monkeypatch)
    monkeypatch.setenv("MUP_SQLCMD", str(tmp_path / "no_such_sqlcmd.exe"))
    monkeypatch.setattr(WT_Launcher.subprocess, "run",
                        lambda cmd, **kw: pytest.fail("配置坏了不得真正 spawn sqlcmd"))
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()

    assert app._simple_query_case_guid("DEMO") == ""
    assert app._simple_query_synthesis_numbers(_CASE_GUID) is None

    logs = _captured_logs(app)
    assert len(logs) == 1, "同一原因只记一次，避免每次探测刷屏"
    assert logs[0].startswith("warning|LocalDB 只读查询失败：sql_config_error"), logs

    # 契约不变：继续失败仍返回空，且不重复记日志
    assert app._simple_query_case_guid("DEMO") == ""
    assert app._simple_query_synthesis_numbers(_CASE_GUID) is None
    assert _captured_logs(app) == []


def test_simple_run_db_query_sqlcmd_missing_when_autodiscover_fails(monkeypatch):
    """未配置 MUP_SQLCMD 且自动发现失败 → sqlcmd_missing（区别于 sql_config_error）。"""
    _clear_mup_sql_env(monkeypatch)

    def _not_found():
        raise RuntimeError("sqlcmd not found; set MUP_SQLCMD")

    monkeypatch.setattr(WT_Launcher.mup_sql, "sqlcmd_path", _not_found)
    monkeypatch.setattr(WT_Launcher.subprocess, "run",
                        lambda cmd, **kw: pytest.fail("无 sqlcmd 不得 spawn"))

    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")
    assert stdout == ""
    assert error.startswith("sqlcmd_missing:"), error


def test_simple_run_db_query_timeout_and_exit_code_reasons(monkeypatch, tmp_path):
    """timeout / exit_code 两个原因 token 的直接覆盖。"""
    import subprocess as _subprocess

    _clear_mup_sql_env(monkeypatch)
    monkeypatch.setenv("MUP_SQLCMD", _fake_sqlcmd_file(tmp_path))

    _capture_run(monkeypatch, returncode=1, stderr="boom")
    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")
    assert stdout == "" and error.startswith("exit_code:"), error
    assert "boom" in error, "非零退出必须把库侧错误文本带上"

    def fake_timeout(cmd, **kwargs):
        raise _subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(WT_Launcher.subprocess, "run", fake_timeout)
    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")
    assert stdout == "" and error.startswith("timeout:"), error

    def fake_missing(cmd, **kwargs):
        raise FileNotFoundError("[WinError 2] exe vanished")

    monkeypatch.setattr(WT_Launcher.subprocess, "run", fake_missing)
    stdout, error = WT_Launcher._simple_run_db_query("SELECT 1;")
    assert stdout == "" and error.startswith("sqlcmd_missing:"), error


def test_simple_query_sql_auth_via_env_vars(monkeypatch, tmp_path):
    """MUP_SQL_USER + MUP_SQL_PASSWORD_FILE：argv 含 -U，密码只走 SQLCMDPASSWORD env。"""
    _clear_mup_sql_env(monkeypatch)
    monkeypatch.setenv("MUP_SQLCMD", _fake_sqlcmd_file(tmp_path))
    monkeypatch.setenv("MUP_SQL_USER", "mup_user")
    pwd_file = tmp_path / "sql_pwd.txt"
    pwd_file.write_text("s3cret!pwd\n", encoding="utf-8")
    monkeypatch.setenv("MUP_SQL_PASSWORD_FILE", str(pwd_file))
    captured = _capture_run(monkeypatch, stdout=_CASE_GUID + "\n")
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()

    guid = app._simple_query_case_guid("DEMO")

    assert guid == _CASE_GUID
    cmd = captured["cmd"]
    assert "-U" in cmd and cmd[cmd.index("-U") + 1] == "mup_user"
    assert captured["kwargs"]["env"].get("SQLCMDPASSWORD") == "s3cret!pwd"
    assert "s3cret!pwd" not in " ".join(str(x) for x in cmd), "密码不得出现在 argv"
    assert _captured_logs(app) == [], "成功路径不产生失败日志"


def test_simple_query_synthesis_numbers_success_rows(monkeypatch, tmp_path):
    """成功路径回归：| 分列解析形状不变（n/error/date/hour），失败通道保持静默。"""
    _clear_mup_sql_env(monkeypatch)
    monkeypatch.setenv("MUP_SQLCMD", _fake_sqlcmd_file(tmp_path))
    captured = _capture_run(
        monkeypatch, stdout="1|||\n2|E01|2026-01-02 03:04:05.000|08\n")
    app = object.__new__(WT_Launcher.LauncherApp)
    app.output_queue = queue.Queue()

    rows = app._simple_query_synthesis_numbers(_CASE_GUID)

    assert rows == [
        {"n": 1, "error": "", "date": "", "hour": ""},
        {"n": 2, "error": "E01", "date": "2026-01-02 03:04:05.000", "hour": "08"},
    ]
    cmd = captured["cmd"]
    assert "-s" in cmd and cmd[cmd.index("-s") + 1] == "|", "综合号查询保持 | 分列"
    sql_text = " ".join(str(x) for x in captured["cmd"])
    sql_input = captured.get("kwargs", {}).get("input", b"")
    if isinstance(sql_input, bytes):
        sql_text += " " + sql_input.decode("utf-8", "ignore")
    elif isinstance(sql_input, str):
        sql_text += " " + sql_input
    assert "ORDER BY o2.Date DESC, o2.Hour_Start DESC, o2.Id DESC" in " ".join(sql_text.split())
    assert _captured_logs(app) == []


# ── 库面完成门（内网模式 B）：不依赖本地 Vault，只读轮询 DB 状态 ──

class _GateVar(object):
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class _StubWaitModule(object):
    """脚本化 mup_compute_wait：记录构造/入参，返回预置 frame。"""

    def __init__(self, frames, raise_cancel=False):
        self.frames = list(frames)
        self.calls = []
        self.init_kwargs = []
        self.raise_cancel = raise_cancel

    def module(self):
        outer = self

        class _Waiter(object):
            def __init__(self, **kwargs):
                outer.init_kwargs.append(kwargs)

            def wait(self, **kwargs):
                outer.calls.append(kwargs)
                if outer.raise_cancel:
                    raise WT_Launcher._SimpleGateCancelled()
                if len(outer.frames) > 1:
                    return dict(outer.frames.pop(0))
                return dict(outer.frames[0])

        import types
        return types.SimpleNamespace(
            ComputeWaiter=_Waiter, KIND_CFD="cfd", KIND_SYNTHESIS="synthesis",
            WaitInputError=ValueError)


def _db_face_app(key="cfd", monkeypatch=None, frames=None, raise_cancel=False):
    app = _make_app(key, None)
    app.simple_gate_db_var = _GateVar(True)
    module = _StubWaitModule(frames or [], raise_cancel=raise_cancel)
    monkeypatch.setattr(WT_Launcher, "_compute_wait_module", module.module)
    monkeypatch.setattr(WT_Launcher.mup_sql, "default_db_name", lambda: "MUPDB")
    return app, module


def test_db_face_cfd_waits_case_and_passes(monkeypatch):
    """勾选库面后：不读本地 Vault，按 Case GUID 只读轮询 DB 状态。"""
    app, module = _db_face_app("cfd", monkeypatch, frames=[{
        "ok": True, "kind": "cfd", "status": "completed",
        "reason": "CFD：全部完成 1/1（1s）", "caseId": _CASE_GUID,
        "counts": {"total": 1, "done": 1}, "targets": [],
    }])
    ctx = {"site": "DEMO", "site_label": "DEMO", "case_prefix": _CASE_GUID,
           "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "cfd", ctx)

    assert ok, reason
    assert "全部完成" in reason
    call = module.calls[0]
    assert call["db"] == "MUPDB"
    assert call["kind"] == "cfd"
    assert call["case_token"] == _CASE_GUID
    assert call["timeout_seconds"] == WT_Launcher.LauncherApp._GATE_CFD_TIMEOUT_SECONDS


def test_db_face_synthesis_waits_expected_numbers_and_skips_vault_export(monkeypatch):
    """综合门按本次建卡号集合等待；库面模式不做 Vault 直取（客户端看不到服务器 Vault）。"""
    app, module = _db_face_app("comprehensive", monkeypatch, frames=[{
        "ok": True, "kind": "synthesis", "status": "completed",
        "reason": "综合：全部完成 2/2（1s）", "caseId": _CASE_GUID,
        "counts": {"total": 2, "done": 2}, "targets": [],
    }])
    app._simple_resolve_expected_ns = lambda ctx: (
        [2, 3], "db-new", [2, 3], [], "")

    def _must_not_export(*_args, **_kwargs):
        raise AssertionError("库面模式不得调用 Vault 直取")

    app._simple_export_after_gate = _must_not_export
    ctx = {"site": "DEMO", "site_label": "DEMO", "case_prefix": _CASE_GUID,
           "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "comprehensive", ctx)

    assert ok, reason
    call = module.calls[0]
    assert call["kind"] == "synthesis"
    assert call["synthesis_numbers"] == [2, 3]
    logs = _captured_logs(app)
    assert any("跳过 Vault 直取" in line for line in logs), logs


def test_db_face_failure_is_fail_closed(monkeypatch):
    app, _module = _db_face_app("cfd", monkeypatch, frames=[{
        "ok": False, "kind": "cfd", "status": "cancelled",
        "reason": "CFD：被取消——Direction=0", "caseId": _CASE_GUID,
        "counts": {"total": 1, "cancelled": 1}, "targets": [],
    }])
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "cfd", ctx)

    assert not ok
    assert "取消" in reason, reason


def test_db_face_synthesis_without_expected_numbers_fails_closed(monkeypatch):
    app, module = _db_face_app("comprehensive", monkeypatch, frames=[])
    app._simple_resolve_expected_ns = lambda ctx: (
        [], "param-table", None, [], "")
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "comprehensive", ctx)

    assert not ok
    assert "没有可等待的综合号" in reason, reason
    assert module.calls == []


def test_db_face_user_stop_propagates_cancellation(monkeypatch):
    """「停止排队」必须能打断库面等待（与 Vault 面同一控制流信号）。"""
    app, _module = _db_face_app("cfd", monkeypatch, raise_cancel=True)
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": ""}

    with pytest.raises(WT_Launcher._SimpleGateCancelled):
        WT_Launcher.LauncherApp._simple_gate_wait_section_impl(app, "cfd", ctx)


class _NarrowingWaitModule(object):
    """库面 CFD 收窄替身：list_case_cfd_ids 给预置集合，wait 记录入参。"""

    def __init__(self, current_ids):
        self.current_ids = list(current_ids)
        self.calls = []

    def module(self):
        outer = self

        class _Waiter(object):
            def __init__(self, **kwargs):
                pass

            def wait(self, **kwargs):
                outer.calls.append(kwargs)
                return {
                    "ok": True, "kind": "cfd", "status": "completed",
                    "reason": "CFD：全部完成 1/1（1s）", "caseId": _CASE_GUID,
                    "counts": {"total": 1, "done": 1}, "targets": [],
                }

        import types
        return types.SimpleNamespace(
            ComputeWaiter=_Waiter, KIND_CFD="cfd", KIND_SYNTHESIS="synthesis",
            WaitInputError=ValueError,
            list_case_cfd_ids=lambda db, token: list(outer.current_ids))


def test_db_face_cfd_waits_only_objects_created_this_run(monkeypatch):
    """审计 U3：发送前基线之外的新 CFD 才进等待集合，历史对象不再拖门。"""
    app = _make_app("cfd", None)
    app.simple_gate_db_var = _GateVar(True)
    old_id = "11111111-1111-1111-1111-111111111111"
    new_id = "22222222-2222-2222-2222-222222222222"
    module = _NarrowingWaitModule([old_id, new_id])
    monkeypatch.setattr(WT_Launcher, "_compute_wait_module", module.module)
    monkeypatch.setattr(WT_Launcher.mup_sql, "default_db_name", lambda: "MUPDB")
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": "",
           "cfd_ids_baseline": [old_id]}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "cfd", ctx)

    assert ok, reason
    assert module.calls[0]["cfd_ids"] == [new_id]


def test_db_face_cfd_without_new_objects_fails_closed(monkeypatch):
    """有基线但发送后没有新增 CFD → 不放行（不是「全都算完了」）。"""
    app = _make_app("cfd", None)
    app.simple_gate_db_var = _GateVar(True)
    old_id = "11111111-1111-1111-1111-111111111111"
    module = _NarrowingWaitModule([old_id])
    monkeypatch.setattr(WT_Launcher, "_compute_wait_module", module.module)
    monkeypatch.setattr(WT_Launcher.mup_sql, "default_db_name", lambda: "MUPDB")
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": "",
           "cfd_ids_baseline": [old_id]}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "cfd", ctx)

    assert not ok
    assert "未发现新的 CFD" in reason, reason
    assert module.calls == []


def test_db_face_synthesis_progress_uses_number_keys_and_expected_ns(monkeypatch):
    """审计 U4：库面进度键 = 综合号，target 带 expectedNs（取消覆盖与 Vault 面一致）。"""
    app = _make_app("comprehensive", None)
    app.simple_gate_db_var = _GateVar(True)
    app._simple_gate_cancelled_ns = [3]
    app._simple_publish_gate_state = lambda *args, **kwargs: None
    app._simple_resolve_expected_ns = lambda ctx: ([2, 3], "db-new", [2, 3], [], "")
    captured = {}

    class _Waiter(object):
        def __init__(self, **kwargs):
            pass

        def wait(self, **kwargs):
            captured.update(kwargs)
            kwargs["on_event"]({
                "kind": "synthesis", "status": "running", "reason": "综合运行中",
                "caseId": _CASE_GUID, "counts": {"total": 2, "done": 1},
                "targets": [
                    {"id": "a1", "synthesisNumber": 2, "state": "done"},
                    {"id": "a2", "synthesisNumber": 3, "state": "running"},
                ],
            })
            return {"ok": True, "kind": "synthesis", "status": "completed",
                    "reason": "综合：全部完成", "caseId": _CASE_GUID,
                    "counts": {"total": 2, "done": 2}, "targets": []}

    import types
    module = types.SimpleNamespace(ComputeWaiter=_Waiter, KIND_CFD="cfd",
                                   KIND_SYNTHESIS="synthesis",
                                   WaitInputError=ValueError)
    monkeypatch.setattr(WT_Launcher, "_compute_wait_module", lambda: module)
    monkeypatch.setattr(WT_Launcher.mup_sql, "default_db_name", lambda: "MUPDB")
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "comprehensive", ctx)

    assert ok, reason
    assert captured["synthesis_numbers"] == [2, 3]
    snapshot = app._simple_gate_progress_snapshot
    assert snapshot["target"]["expectedNs"] == [2, 3]
    assert snapshot["progress"]["states"] == {"2": "done", "3": "running"}
    merged = app._simple_apply_cancel_states(snapshot)
    assert merged["progress"]["states"]["3"] == "cancelled"
    assert merged["progress"]["states"]["2"] == "done"


def test_blank_gate_face_keeps_vault_path(monkeypatch):
    """未勾选/无界面变量：仍走 Vault 面（本次接线不改变默认行为）。"""
    app = _make_app("cfd", None)
    monkeypatch.setattr(mup_paths, "vault_root", lambda: "")
    ctx = {"site": "DEMO", "case_prefix": _CASE_GUID, "build_error": ""}

    ok, reason = WT_Launcher.LauncherApp._simple_gate_wait_section_impl(
        app, "cfd", ctx)

    assert not ok
    assert "vault" in reason.lower() or "Vault" in reason, reason
