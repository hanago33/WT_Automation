# encoding: utf-8
"""CFD 结果登记：真实命名族判定 + `CFDResultFiles` 9 族只读指纹 + 七态门双通道收敛。

钉的是监控探查 §7-① 那个高危缺口：`is_result_for` 过去默认 `{cfdId}_` 数字前缀，
而本机真实 `RESULT_FILES`/`CFDResultFiles.DisplayName` 前缀是 `Cases.Id`（Case GUID）
⇒ named 模式零命中、永不 completed、只会 timeout。

全程 mock，**不连库**：探针用假的 `mw._query_rows`，判定环用 `make_scan` 假 vault。
金样形状来自只读实扫（16 个 CFD × 恰好 9 行 / 9 个具名族），不是构造出来的理想名。
"""
import unittest
from unittest.mock import patch

import mup_completion_watch as mw
import mup_vault_names as mvn

BIN = mw.BIN_DIR
RES = mw.RESULT_DIR

CASE_GUID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_GUID = "0fcade06-0e0d-4a1c-907d-3a4f62e7c240"
MAPPING_ELEMENT_GUID = "2d459fd9-c918-418a-8e7f-52d9e7b4db8f"

# 金样：CFD 0fcade06…（Direction=315, Stability=2）名下 DB 登记的 9 行 DisplayName
GOLDEN_RESULT_NAMES = (
    CASE_GUID + "_convergence_3152.cvg",
    CASE_GUID + "_field_3152.bin",
    CASE_GUID + "_inputField_3152.bin",
    CASE_GUID + "_result_3152.dat",
    CASE_GUID + "_mesomean_3152.dat",
    CASE_GUID + "_shear_3152.dat",
    CASE_GUID + "_migal_3152.txt",
    CASE_GUID + "_" + MAPPING_ELEMENT_GUID + "_3152.surf",
    CASE_GUID + "_DR_3152.xml",
)


def cfg(**overrides):
    return mw.DEFAULT_CONFIG._replace(**overrides)


def run_to_terminal(watcher, max_polls=200):
    out = None
    for _ in range(max_polls):
        out = watcher.poll()
        if out["status"] != mw.WAITING:
            break
        watcher._advance()
    return out


class TestResultNamingFamilies(unittest.TestCase):
    """leaf 的 CFD 结果命名族：真实 Case GUID 前缀必须认，数字前缀只是 legacy 通道。"""

    def test_family_table_has_nine_discriminators(self):
        self.assertEqual(len(mvn.CFD_RESULT_DISCRIMINATORS), 9)
        self.assertEqual(mvn.CFD_RESULT_FAMILY_COUNT, 9)
        for discriminator, _kind, ext in mvn.CFD_RESULT_FAMILIES:
            self.assertTrue(discriminator.startswith("MTDFileCFDResult"), discriminator)
            self.assertTrue(ext.startswith("."), ext)

    def test_golden_name_does_not_match_numeric_counter_prefix(self):
        """§7-① 现场：真实命名对 `{cfdId}_` 零命中（这条钉住「老假设为何会永远 timeout」）。"""
        for name in GOLDEN_RESULT_NAMES:
            self.assertFalse(mvn.is_result_for(name, 7), name)
            self.assertFalse(mvn.is_result_for(name, 3152), name)

    def test_golden_names_match_their_case_guid_prefix(self):
        for name in GOLDEN_RESULT_NAMES:
            self.assertTrue(mvn.is_result_for(name, case_prefix=CASE_GUID), name)
            # 只知道 GUID 时也能走 cfd_id 参数：GUID 前缀不再被当成数字计数器
            self.assertTrue(mvn.is_result_for(name, CASE_GUID), name)
        self.assertFalse(mvn.is_result_for(GOLDEN_RESULT_NAMES[0], case_prefix=CFD_GUID))

    def test_prefix_match_is_case_insensitive(self):
        self.assertTrue(mvn.is_result_for(
            CASE_GUID.upper() + "_convergence_3152.cvg", case_prefix=CASE_GUID.upper()))
        self.assertTrue(mvn.is_result_for(
            CASE_GUID + "_convergence_3152.cvg", case_prefix=CASE_GUID.upper()))

    def test_legacy_numeric_prefix_still_supported(self):
        """旧 vault / 旧测试的 `{n}_` 形状不许被这次修复打挂。"""
        self.assertTrue(mvn.is_result_for("7_DR_0001.xml", 7))
        self.assertTrue(mvn.is_result_for("7_XYGRID_001.grd", 7))
        self.assertFalse(mvn.is_result_for("12_DR_0001.xml", 7))
        self.assertTrue(mvn.is_result_for("7_DR_0001.xml", None))

    def test_empty_inputs_are_not_matches(self):
        self.assertFalse(mvn.is_result_for("", 7))
        self.assertFalse(mvn.is_result_for(None, 7))
        self.assertFalse(mvn.is_result_for("x.dat", ""))
        self.assertFalse(mvn.is_result_for("x.dat", case_prefix=""))

    def test_alias_still_points_at_the_same_function(self):
        self.assertIs(mvn.is_new_result_for, mvn.is_result_for)

    def test_attribution_labels_the_channel_used(self):
        self.assertEqual(mvn.cfd_result_attribution(case_prefix=CASE_GUID), "case_guid")
        self.assertEqual(mvn.cfd_result_attribution(cfd_id=CASE_GUID), "case_guid")
        self.assertEqual(mvn.cfd_result_attribution(cfd_id=7), "cfd_counter")
        self.assertEqual(mvn.cfd_result_attribution(cfd_id=None), "other")
        # 空 Case 前缀是调用方错误：匹配面 fail-closed，归因面也不许冒充 GUID 通道
        self.assertEqual(mvn.cfd_result_attribution(case_prefix=""), "other")

    def test_nine_golden_names_cover_nine_distinct_families(self):
        kinds = mvn.cfd_result_family_tokens(GOLDEN_RESULT_NAMES)
        self.assertEqual(len(kinds), 9, kinds)
        self.assertEqual(mvn.cfd_result_family(GOLDEN_RESULT_NAMES[0]),
                         ("convergence", "3152"))
        self.assertEqual(mvn.cfd_result_family(GOLDEN_RESULT_NAMES[3]), ("result", "3152"))
        self.assertEqual(mvn.cfd_result_family(GOLDEN_RESULT_NAMES[8]), ("dr", "3152"))
        # Surf 的中段是绘图元素 GUID，不是 kind 词：只能按扩展名认
        self.assertEqual(mvn.cfd_result_family(GOLDEN_RESULT_NAMES[7]), ("surf", "3152"))

    def test_family_parser_is_not_confused_by_other_shapes(self):
        self.assertIsNone(mvn.cfd_result_family("readme.txt"))
        self.assertIsNone(mvn.cfd_result_family(CASE_GUID + "_convergence.cvg"))
        self.assertIsNone(mvn.cfd_result_family(""))
        self.assertIsNone(mvn.cfd_result_family(CASE_GUID + "_unknownkind_3152.dat"))


class TestReadOnlyFingerprintProbe(unittest.TestCase):
    """`CFDResultFiles × Files.Discriminator` 只读指纹：SQL 形状 + unknown/missing 分离。"""

    def test_per_cfd_probe_sql_shape_is_read_only(self):
        import mup_cfd_import as cfd
        captured = []

        def _rows(db, sql, *a, **kw):
            captured.append(sql)
            return [["9", "9"]]
        with patch.object(cfd.mw, "_query_rows", side_effect=_rows):
            res = cfd.probe_cfd_result_families("MUPLocalDb_test", CFD_GUID)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["families"], 9)
        self.assertTrue(res.data["complete"])
        self.assertEqual(res.data["expected_families"], 9)
        joined = " ".join(captured)
        self.assertIn("COUNT(DISTINCT f.Discriminator)", captured[0])
        self.assertIn("FROM dbo.CFDResultFiles crf", captured[0])
        self.assertIn("JOIN dbo.Files f ON f.Id=crf.FileId", captured[0])
        # 字面量走 mw._sql_literal（nvarchar 列用 N'…' 前缀），这里只断「绑到了这个 CFD」
        self.assertIn("crf.CFDId=", captured[0])
        self.assertIn(CFD_GUID, captured[0])
        for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "EXEC "):
            self.assertNotIn(forbidden, joined.upper(), joined)

    def test_six_of_nine_is_incomplete_not_unknown(self):
        """部分登记（3 族）= 明确「没齐」，与「连不上」是两回事。"""
        import mup_cfd_import as cfd
        with patch.object(cfd.mw, "_query_rows",
                          side_effect=lambda db, sql, *a, **kw: [["3", "3"]]):
            res = cfd.probe_cfd_result_families("MUPLocalDb_test", CFD_GUID)
        self.assertTrue(res.ok)
        self.assertFalse(res.data["complete"])
        self.assertEqual(res.data["families"], 3)

    def test_query_failure_is_db_guard_not_zero(self):
        import mup_cfd_import as cfd

        def _boom(db, sql, *a, **kw):
            raise RuntimeError("sqlcmd not found")
        with patch.object(cfd.mw, "_query_rows", side_effect=_boom):
            res = cfd.probe_cfd_result_families("MUPLocalDb_test", CFD_GUID)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, cfd.mw.ImportCode.DB_GUARD)
        self.assertEqual(res.exit_code(), 4)

    def test_blank_id_is_input_error(self):
        import mup_cfd_import as cfd
        with patch.object(cfd.mw, "_query_rows") as rows:
            res = cfd.probe_cfd_result_families("MUPLocalDb_test", "  ")
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code(), 2)
        rows.assert_not_called()

    def test_site_name_quoting_is_escaped_in_probe(self):
        import mup_cfd_import as cfd
        captured = []
        with patch.object(cfd.mw, "_query_rows",
                          side_effect=lambda db, sql, *a, **kw: captured.append(sql) or [["9", "9"]]):
            cfd.probe_cfd_result_families("MUPLocalDb_test", "O'Brien")
        self.assertIn("O''Brien", captured[0])

    def test_case_probe_links_case_to_cfd_through_computation_object(self):
        """三套 id 空间互不相通：Case GUID → CFD GUID 必须经 ComputationObject 链接。"""
        import mup_cfd_import as cfd
        captured = []

        def _rows(db, sql, *a, **kw):
            captured.append(sql)
            return [[CFD_GUID, "9", "9"],
                    ["31ca750d-cc60-4af1-99f6-53da268c6e80", "4", "4"]]
        with patch.object(cfd.mw, "_query_rows", side_effect=_rows):
            res = cfd.probe_case_result_families("MUPLocalDb_test", CASE_GUID)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["cfd_total"], 2)
        self.assertEqual(res.data["complete_count"], 1)
        self.assertEqual(res.data["complete_ids"], [CFD_GUID])
        sql = captured[0]
        self.assertIn("FROM dbo.CFDResultFiles crf", sql)
        self.assertIn("JOIN dbo.Files f ON f.Id=crf.FileId", sql)
        self.assertIn("SELECT c.Id FROM dbo.CFD c JOIN dbo.ComputationObject co", sql)
        self.assertIn("co.CFD_Id=c.Id", sql)
        self.assertIn("co.Parent_Id=", sql)
        self.assertIn(CASE_GUID, sql)
        self.assertIn("co.Discriminator=", sql)
        self.assertIn("DASCFDObject", sql)
        self.assertIn("GROUP BY crf.CFDId", sql)
        self.assertNotIn("INSERT", sql.upper())

    def test_malformed_probe_rows_are_dropped_not_counted(self):
        import mup_cfd_import as cfd
        with patch.object(cfd.mw, "_query_rows",
                          side_effect=lambda db, sql, *a, **kw: [["only-one-cell"],
                                                                 [CFD_GUID, "n/a", "9"]]):
            res = cfd.probe_case_result_families("MUPLocalDb_test", CASE_GUID)
        self.assertTrue(res.ok)
        self.assertEqual(res.data["cfd_total"], 0)

    def test_family_constants_are_shared_not_copied(self):
        """owner 只有一个：cfd 侧的族表必须是 leaf 的同一份，别再长出第二套 9 件清单。"""
        import mup_cfd_import as cfd
        self.assertEqual(cfd.CFD_RESULT_FAMILIES, mvn.CFD_RESULT_DISCRIMINATORS)
        self.assertEqual(cfd.CFD_RESULT_FAMILY_COUNT, mvn.CFD_RESULT_FAMILY_COUNT)


class TestGateConvergenceTwoChannels(unittest.TestCase):
    """七态门的第三条判据：文件面走真实前缀；DB 指纹补齐时不再永远 timeout。"""

    def _watcher(self, scan, clock, **kw):
        kw.setdefault("expected_ids", {7: None})
        w = mw.MupCompletionWatcher(
            r"X:\vault", cfd_ids=(7,),
            cfg=cfg(stable_polls=1, stable_min_seconds=1.0, results_stable_polls=0,
                    timeout_seconds=40.0),
            clock=clock, scan=scan, **kw)
        w.sent_wall = 900.0
        w.capture_baseline()
        scan.state[BIN]["CALCUL_log_out_7.xml"] = (1400, 1000.0)
        clock.advance(20.0)
        return w

    def test_numeric_prefix_assumption_times_out_on_real_names(self):
        """未接线（无前缀、无探针）时行为与改动前一致：真实命名下不完成。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        w = self._watcher(scan, clock)
        for index, name in enumerate(GOLDEN_RESULT_NAMES):
            scan.state[RES][name] = (40 + index, 1000.0)
        out = run_to_terminal(w)
        self.assertEqual(out["status"], "timeout", out)

    def test_case_prefix_channel_completes_on_real_names(self):
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        w = self._watcher(scan, clock, case_prefix=CASE_GUID)
        for index, name in enumerate(GOLDEN_RESULT_NAMES):
            scan.state[RES][name] = (40 + index, 1000.0)
        out = run_to_terminal(w)
        self.assertEqual(out["status"], "completed", out)
        self.assertTrue(out["exportAllowed"], out)
        self.assertEqual(out["diagnostics"]["resultChannels"]["7"], "file_prefix", out)
        self.assertEqual(out["diagnostics"]["resultAttribution"], "case_guid", out)
        self.assertIn("文件面前缀命中", out["reason"])

    def test_db_fingerprint_alone_never_unblocks_without_file_hits(self):
        """2026-11-05 把关裁决：文件面零命中时，DB 侧 9 族齐套**不得**把门抬过 → timeout。

        （A 版曾因 `file_hits or db_ready is True` 放行，被审计判为缺陷；此处改为断言
        完成门仍卡死，DB 指纹只作交叉校验、绝不成为放行通道。）
        """
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        asked = []

        def _probe(cid):
            asked.append(cid)
            return True
        w = self._watcher(scan, clock, result_probe=_probe)
        out = run_to_terminal(w)
        self.assertNotEqual(out["status"], "completed", out)
        self.assertEqual(asked[0], 7)
        self.assertEqual(out["diagnostics"]["resultChannels"]["7"], "none", out)
        self.assertNotIn("文件面前缀命中", out["reason"])
        self.assertEqual(out["diagnostics"]["dbFingerprint"]["expectedFamilies"], 9)
        self.assertTrue(out["diagnostics"]["dbFingerprint"]["queried"])

    def test_incomplete_fingerprint_does_not_relax_the_gate(self):
        """探针说没齐 → 依旧不完成：新增通道只能提前放行「已登记齐套」，不能放宽门。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        w = self._watcher(scan, clock, result_probe=lambda cid: False)
        out = run_to_terminal(w)
        self.assertNotEqual(out["status"], "completed", out)
        self.assertEqual(out["diagnostics"]["resultChannels"]["7"], "none", out)
        self.assertFalse(out["exportAllowed"], out)

    def test_unknown_fingerprint_falls_back_to_file_face(self):
        """探针判不了（None/未连库）= 不表态：仍由文件面决定，与改动前一致。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        w = self._watcher(scan, clock, result_probe=lambda cid: None)
        scan.state[RES]["7_DR_001.xml"] = (40, 1000.0)
        out = run_to_terminal(w)
        self.assertEqual(out["status"], "completed", out)
        self.assertEqual(out["diagnostics"]["resultChannels"]["7"], "file_prefix", out)

    def test_fingerprint_alone_never_bypasses_logout_conditions(self):
        """红线：DB 指纹只补第三条判据。没有新鲜 logout（条件 1/2）就不许完成。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(bin_files={}, result_files={})
        w = mw.MupCompletionWatcher(
            r"X:\vault", cfd_ids=(7,), expected_ids={7: None},
            cfg=cfg(stable_polls=1, stable_min_seconds=1.0, results_stable_polls=0,
                    timeout_seconds=40.0, startup_grace_seconds=1e12),
            clock=clock, scan=scan, sent_wall=900.0,
            result_probe=lambda cid: True)
        w.capture_baseline()
        out = run_to_terminal(w)
        self.assertNotEqual(out["status"], "completed", out)
        self.assertFalse(out["exportAllowed"], out)

    def test_probe_exception_is_diagnostics_only(self):
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})

        def _boom(cid):
            raise RuntimeError("login failed")
        w = self._watcher(scan, clock, result_probe=_boom)
        out = run_to_terminal(w)
        self.assertNotEqual(out["status"], "completed", out)
        self.assertTrue(out["diagnostics"]["probeErrors"], out)
        self.assertIn("login failed", out["diagnostics"]["probeErrors"][0])

    def test_complete_fingerprint_is_asked_once_not_every_poll(self):
        """齐套是单调事实：命中后不再每轮重复打 sqlcmd（性能面，§2 顺序 2/3）。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        calls = []

        def _probe(cid):
            calls.append(cid)
            return True
        w = self._watcher(scan, clock, result_probe=_probe)
        run_to_terminal(w)
        self.assertEqual(len(calls), 1, calls)

    def test_default_callers_get_the_pre_change_behaviour(self):
        """不传新参数时，旧的 `{n}_` 前缀金样照样完成（向后兼容钉住）。"""
        clock = mw.FakeClock(1000.0)
        scan = mw.make_scan(result_files={})
        w = self._watcher(scan, clock)
        scan.state[RES]["7_DR_001.xml"] = (40, 1000.0)
        out = run_to_terminal(w)
        self.assertEqual(out["status"], "completed", out)
        self.assertIn("7_DR_001.xml", out["newResults"])
        self.assertEqual(out["diagnostics"]["resultAttribution"], "cfd_counter", out)


class TestGateWiringPassThrough(unittest.TestCase):
    """接线：CompletionGate 把两条通道透传给 watcher，门层自己不连库。"""

    def _gate(self, fresh_names=(), **kw):
        """假门 + 假 vault：第 2 次扫描起才出现新鲜 logout（基线之后新增，C1 语义）。

        `fresh_names` 是要在基线之后出现的 `RESULT_FILES` 条目；不给就是「文件面零命中」，
        正好用来验 DB 指纹这条替代通道。
        """
        import mup_completion

        scan = mw.make_scan(result_files={})
        clock = mw.FakeClock(1000.0)
        state = {"scans": 0}

        def _scan(root, dirs):
            state["scans"] += 1
            if state["scans"] > 1:      # 第 1 次是 capture_baseline，不能把信号算进基线
                scan.state[BIN].setdefault("CALCUL_log_out_7.xml", (1400, 1000.0))
                for index, name in enumerate(fresh_names):
                    scan.state[RES].setdefault(name, (40 + index, 1000.0))
            return {key: dict(value) for key, value in scan.state.items()}

        gate = mup_completion.CompletionGate(
            r"X:\vault", clock=clock, poll_interval=1.0, silence_seconds=1.0,
            list_procs=lambda: [], sleep=lambda seconds: None, scan=_scan, **kw)
        return gate, scan, clock

    def test_gate_forwards_case_prefix_and_probe(self):
        calls = []
        gate, _scan, _clock = self._gate(case_prefix=CASE_GUID,
                                         result_probe=lambda cid: calls.append(cid) or True)
        self.assertEqual(gate.case_prefix, CASE_GUID)
        self.assertIsNotNone(gate.result_probe)
        # 门层自己不连库：只把 callable 透传给 watcher，所以构造阶段一次都不该问
        self.assertEqual(calls, [], "构造门时就调了探针（副作用提前）")
        # 透传落点检查：watcher 必须收到同一对通道参数
        import inspect
        source = inspect.getsource(gate.wait_cfd)
        self.assertIn("case_prefix=self.case_prefix", source)
        self.assertIn("result_probe=self.result_probe", source)
        gate_source = inspect.getsource(inspect.getmodule(gate))
        self.assertNotIn("sqlcmd", gate_source, "门层不该自己连库（红线：判定环不连 LocalDB）")

    def test_gate_defaults_keep_old_semantics(self):
        gate, _scan, _clock = self._gate()
        self.assertEqual(gate.case_prefix, "")
        self.assertIsNone(gate.result_probe)

    def test_gate_wait_cfd_completes_through_case_prefix(self):
        """端到端（文件面走真实前缀）：金样命名 + case_prefix ⇒ completed。"""
        gate, _scan, _clock = self._gate(fresh_names=GOLDEN_RESULT_NAMES,
                                         case_prefix=CASE_GUID)
        frame = gate.wait_cfd(7, send_wall=900.0, timeout_seconds=60.0,
                              result_sig_stable=0)
        self.assertEqual(frame["status"], "completed", frame)
        self.assertTrue(frame["exportAllowed"], frame)
        self.assertEqual(frame["diagnostics"]["resultAttribution"], "case_guid", frame)

    def test_gate_wait_cfd_never_completes_through_db_fingerprint_alone(self):
        """2026-11-05 把关裁决：无文件面命中时，DB 指纹齐套不得让 wait_cfd 判 completed。"""
        import mup_completion

        asked = []
        gate, scan, clock = self._gate(result_probe=lambda cid: asked.append(cid) or True)
        # 只放真实命名的结果件（数字前缀一个都没有）：文件面前缀零命中，
        # 老 bug（A 版 `or db_ready` ）会凭 DB 齐套放行；审核纠正后必须仍 timeout。
        for index, name in enumerate(GOLDEN_RESULT_NAMES):
            scan.state[RES][name] = (40 + index, 500.0)   # 基线内旧件，不算新增
        frame = gate.wait_cfd(7, send_wall=900.0, timeout_seconds=40.0,
                              result_sig_stable=0)
        self.assertTrue(asked, "result_probe 仍应透传（只读交叉校验）到判定环")
        self.assertEqual(frame["status"], "timeout", frame)
        self.assertFalse(frame["ok"], frame)
        self.assertFalse(frame["exportAllowed"], frame)
        self.assertEqual(frame["newResults"], [], frame)
        self.assertEqual(gate.case_prefix, "")
        self.assertIsNone(frame["diagnostics"]["casePrefix"])

    def test_gate_wait_cfd_attaches_db_crosscheck_on_case_prefix_completion(self):
        """端到端：真实命名 + Case GUID 前缀命中 ⇒ completed，且 DB 指纹附上交叉校验标签。

        2026-11-05 把关裁决：文件面完成时，DB 指纹**应**作为只读交叉校验打入帧，
        带 gateUse="cross-check-only" 与 pendingRealCompute=True，但绝不夺门。
        """
        gate, _scan, _clock = self._gate(
            fresh_names=GOLDEN_RESULT_NAMES, case_prefix=CASE_GUID,
            result_probe=lambda cid: True)
        frame = gate.wait_cfd(7, send_wall=900.0, timeout_seconds=60.0,
                              result_sig_stable=0)
        self.assertEqual(frame["status"], "completed", frame)
        self.assertTrue(frame["exportAllowed"], frame)
        self.assertEqual(frame["diagnostics"]["resultAttribution"], "case_guid", frame)
        cross = frame["diagnostics"].get("dbCrossCheck") or {}
        self.assertEqual(cross.get("gateUse"), "cross-check-only", frame)
        self.assertTrue(cross.get("pendingRealCompute"), frame)
        self.assertTrue(cross.get("available"), frame)

    def test_module_level_helper_exposes_the_new_channels(self):
        import inspect

        import mup_completion_watch
        signature = inspect.signature(mup_completion_watch.MupCompletionWatcher.__init__)
        for name in ("case_prefix", "result_probe"):
            self.assertIn(name, signature.parameters)
        gate_signature = inspect.signature(mup_completion_watch.wait_for_calculation_completion)
        self.assertIn("case_prefix", gate_signature.parameters)


if __name__ == "__main__":
    unittest.main()
