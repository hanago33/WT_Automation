# encoding: utf-8
"""MUP CFD / 综合计算完成等待器 —— **数据库状态面**（只读轮询）。

定位（与既有完成门的分工，先读这段再改判定）
------------------------------------------------
  · `mup_completion_watch` / `mup_completion.CompletionGate` —— **Vault 文件面**判据：
    logout 新鲜稳定 + 结果文件族齐套。GUI「简单串链」的段间完成门用它；它**不连库**。
  · 本模块 —— **DB 状态面**判据：
      CFD：`CFDOutputs.ExecutionStatus/ErrorCode` + `CFDResultFiles×Files` 族数；
      综合：`WROutputs.ExecutionStatus/ErrorCode`（注意表名没有 W 与 Analysis 之间的下划线：
      `WRAnalysis_Id`）。
    面向内网模式 B：Vault 在服务器、客户端不可见，只有 SQL 可达时，文件面判据不可用。

  两个面回答的是不同证据上的「算完没有」，**可能不一致**（写者 9 族门禁 /
  `ExecutionStatus==2` / Vault 文件三口径，见
  `docs/04-调研与对标/业务流顺序依赖审计_20261119.md`）。本模块不宣称与 Vault 面
  等价；它只对库面事实负责，并在 frame 里如实给出每个对象的证据列。

红线
----
只读 SELECT；绝不 INSERT/UPDATE/DELETE；绝不发送、启动 MUP/求解器、碰 HASP/许可；
生产库只读查询允许（本模块没有任何写路径）。

判定规则（逐对象）
------------------
CFD（目标 = Case 下 `ComputationObject.Discriminator='DASCFDObject'`，可按
`CFD.Stability` 过滤——与综合写者选 CFD 链接的口径一致）：
  outputsRows  = `CFDOutputs` 行数（创建期不变量：恰 1 行；0/多行 → 坏对象，fail-closed）
  status       = `MAX(ExecutionStatus)`（ProcessStatusEnum：Unknown=0 / Running=1 / Executed=2）
  error        = `MAX(ErrorCode)` 文本
  families     = `COUNT(DISTINCT Files.Discriminator)`（金样 9 族齐套）
  分类：ErrorCode 非空 → `cancelled`（含 1000#Cancelled）或 `failed`（终态，立即停）；
        status=2 且 families>=9 → `done`；status=2 且 families<9 → `gaps`（继续等，
        `--allow-gaps` 可提前接受）；status=1 → `running`；status=0 → `pending`；
        其余 → `unknown`（继续等，超时定论）。
综合（目标 = Case 下按 Name/SynthesisNumber/Id 选中，或一组 SynthesisNumber）：
  outputsRows  = `WROutputs` 行数（0/多行 → fail-closed）
  status/error = 同上；status=2 且 error 空 → `done`。
  注意实库中「取消」可以是 status=2 + ErrorCode='1000#Cancelled'（DEMO 综合1 实测），
  所以**错误列优先于状态列**，不能只看 ExecutionStatus。
  按一组综合号等待时，**尚未建卡**的号是 `pending`（继续等），不是 error：
  发送进程退出与建卡落库之间可能有秒级先后，过早定论会把正常发送判死。

聚合：cancelled > failed > error > waiting > completed_with_gaps > completed；
有任一 failed/cancelled/error → 立即返回（不再空等）；全部 done → 完成；
只有 gaps → 默认继续等（登记可能晚于状态），`--allow-gaps` 时接受为
`completed_with_gaps`；到 deadline → `timeout`（带逐对象状态）。

退出码（CLI）：0 完成；2 输入/读库错误（含目标不存在、Case 无 CFD）；3 failed/
cancelled；4 超时或 `--once` 时尚未完成。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter

import mup_vault_names
import mup_weather_import as mw

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
EXIT_OK = 0
EXIT_INPUT = 2
EXIT_FAILED = 3
EXIT_TIMEOUT = 4

KIND_CFD = "cfd"
KIND_SYNTHESIS = "synthesis"

DEFAULT_TIMEOUT_SECONDS = 3600.0   # 与 CompletionGate 的默认一致；生产按需 --timeout-min
DEFAULT_POLL_SECONDS = 30.0        # DB 只读轮询，内网走网络也不宜更密

DISC_CFD_OBJECT = "DASCFDObject"
FAMILY_COUNT = int(mup_vault_names.CFD_RESULT_FAMILY_COUNT)

# 终态 / 中间态（与 mup_completion_watch 的七态词表兼容；本模块不产生 stalled：
# DB 面看不到「在跑但无写入」的进程信号，失速定论交给超时）。
_TARGET_STATES = ("done", "gaps", "pending", "running", "unknown",
                  "failed", "cancelled", "bad_outputs")
_TERMINAL_BAD = ("failed", "cancelled", "bad_outputs")
_CANCEL_MARKERS = ("1000#cancelled", "cancelled", "canceled")


class WaitInputError(ValueError):
    """目标解析失败（站点不存在/多 Case/无 CFD 对象/选不中综合等）。"""


def _default_query(db, sql):
    """读通道：委托 mup_weather_import._query_rows（底层 = mup_sql.run_sql，
    尊重 MUP_SQL_BACKEND=dotnet，内网不依赖 sqlcmd）。返回 list[list[str]]。"""
    return mw._query_rows(db, sql)


def _lit(value):
    """GUID/ASCII 字面量：与仓库其他模块同口径（N'...'）。"""
    return mw._sql_literal(str(value))


def _text(value):
    """可能含中文的用户文本字面量：mw._sql_text 走 UTF-16LE hex，代码页无关。"""
    return mw._sql_text(str(value))


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 目标解析
# ---------------------------------------------------------------------------
def resolve_case_id(query, db, token):
    """Case 身份解析：GUID 直接用；否则按站点名查，且必须**唯一**。

    返回库内 Case GUID 字符串。找不到 / 站点下多个 Case → WaitInputError
    （不猜「唯一站点」，与 export_result 的身份链同一条 fail-closed 原则）。
    """
    token = str(token or "").strip()
    if not token:
        raise WaitInputError("必须给 --case（Case GUID 或站点名）")
    if mup_vault_names.is_guid(token):
        rows = query(db, "SELECT Id FROM dbo.Cases WHERE Id={};".format(_lit(token)))
        if not rows:
            raise WaitInputError("Case GUID 在库中不存在: {}".format(token))
        return str(rows[0][0]).strip()
    rows = query(
        db,
        "SELECT c.Id FROM dbo.Cases c JOIN dbo.Sites s ON s.Id=c.Parent_Id "
        "WHERE s.Name={};".format(_text(token)))
    if not rows:
        raise WaitInputError("站点不存在（或没有 Case）: {}".format(token))
    if len(rows) > 1:
        raise WaitInputError(
            "站点 {} 下有 {} 个 Case，无法唯一确定目标；请直接用 --case 给 Case GUID".format(
                token, len(rows)))
    return str(rows[0][0]).strip()


def list_case_cfd_ids(db, case_token, query=None):
    """只读列出 Case 下全部 CFD 对象 Id（`ComputationObject.Id`）。

    用途：库面完成门在发送前拍基线、发送后取差集，只等**本轮新建**的 CFD，
    避免 Case 里历史遗留的 pending/坏对象把门拖到超时（审计 U3）。
    `query` 可注入（测试零真实库）；读库失败照常上抛，由调用方决定是否降级。
    """
    q = query if query is not None else _default_query
    case_id = resolve_case_id(q, db, case_token)
    rows = q(
        db,
        "SELECT co.Id FROM dbo.ComputationObject co "
        "WHERE co.Parent_Id={} AND co.Discriminator={} "
        "ORDER BY co.Id;".format(_lit(case_id), _lit(DISC_CFD_OBJECT)))
    ids = []
    for row in rows or ():
        value = str(row[0]).strip() if row and row[0] is not None else ""
        if value:
            ids.append(value)
    return ids


def _cfd_targets(query, db, case_id, stability=None, cfd_ids=None):
    """Case 下 CFD 对象的库面状态（逐对象一行）。

    `co.Id` 是 `ComputationObject.Id`，也就是 `WRAAnalysis_CFDs.CFD_Id` 指向的身份；
    `cfd.Id` 只是 `CFD` 子表主键。CLI 的 --cfd-id 收前者，与综合链接身份一致。
    """
    where = ["co.Parent_Id={}".format(_lit(case_id)),
             "co.Discriminator={}".format(_lit(DISC_CFD_OBJECT))]
    if stability is not None:
        where.append("cfd.Stability={}".format(int(stability)))
    if cfd_ids:
        for cid in cfd_ids:
            if not mup_vault_names.is_guid(str(cid)):
                raise WaitInputError("--cfd-id 不是标准 GUID: {}".format(cid))
        where.append("co.Id IN ({})".format(",".join(_lit(x) for x in cfd_ids)))
    sql = (
        "SELECT co.Id, "
        "ISNULL(CONVERT(nvarchar(20), cfd.Direction), ''), "
        "ISNULL(CONVERT(nvarchar(20), cfd.Stability), ''), "
        "(SELECT COUNT(*) FROM dbo.CFDOutputs o WHERE o.CFD_Id=cfd.Id), "
        "ISNULL((SELECT MAX(o.ExecutionStatus) FROM dbo.CFDOutputs o "
        "        WHERE o.CFD_Id=cfd.Id), -1), "
        "ISNULL((SELECT MAX(CONVERT(nvarchar(200), o.ErrorCode)) FROM dbo.CFDOutputs o "
        "        WHERE o.CFD_Id=cfd.Id), ''), "
        "(SELECT COUNT(DISTINCT f.Discriminator) FROM dbo.CFDResultFiles crf "
        " JOIN dbo.Files f ON f.Id=crf.FileId WHERE crf.CFDId=cfd.Id) "
        "FROM dbo.ComputationObject co JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id "
        "WHERE {} ORDER BY cfd.Direction, co.Id;".format(" AND ".join(where)))
    return query(db, sql)


def _synthesis_targets(query, db, case_id, selector=None, numbers=None,
                       all_rows=False):
    """Case 下按名称/序号/Id（或一组序号）选中综合。

    返回 (Id, Name, Number, outputs 行数, status, error)。`numbers` 非 None 时按集合
    查询；未建卡的号不出现在结果里，由调用方补 `pending` 目标（不是 error）。
    `all_rows=True`（预检摘要用）列出 Case 下全部综合，不需要选择器。
    """
    if all_rows:
        condition = "1=1"
        cond_column = None
    elif numbers is not None:
        nums = sorted({int(n) for n in numbers})
        if not nums:
            raise WaitInputError("综合等待必须给至少一个综合号")
        condition = "a.SynthesisNumber IN ({})".format(
            ",".join(str(n) for n in nums))
        cond_column = "SynthesisNumber"
    else:
        selector = str(selector or "").strip()
        if not selector:
            raise WaitInputError("综合等待必须给目标综合（名称/序号/Id）")
        cond_column = None
        condition = None
        if mup_vault_names.is_guid(selector):
            condition = "a.Id={}".format(_lit(selector))
            cond_column = "Id"
        elif selector.isdigit():
            condition = "a.SynthesisNumber={}".format(int(selector))
            cond_column = "SynthesisNumber"
        else:
            condition = "a.Name={}".format(_text(selector))
            cond_column = "Name"
    sql = (
        "SELECT a.Id, a.Name, a.SynthesisNumber, "
        "(SELECT COUNT(*) FROM dbo.WROutputs o WHERE o.WRAnalysis_Id=a.Id), "
        "ISNULL((SELECT MAX(o.ExecutionStatus) FROM dbo.WROutputs o "
        "        WHERE o.WRAnalysis_Id=a.Id), -1), "
        "ISNULL((SELECT MAX(CONVERT(nvarchar(200), o.ErrorCode)) FROM dbo.WROutputs o "
        "        WHERE o.WRAnalysis_Id=a.Id), '') "
        "FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
        "WHERE co.Parent_Id={} AND {} "
        "ORDER BY a.SynthesisNumber;".format(_lit(case_id), condition))
    rows = query(db, sql)
    if not rows and numbers is None and not all_rows:
        raise WaitInputError(
            "在 Case {} 下按 {}={!r} 找不到综合对象".format(case_id, cond_column, selector))
    return rows


# ---------------------------------------------------------------------------
# 分类与聚合
# ---------------------------------------------------------------------------
def _error_state(error):
    text = str(error or "").strip().lower()
    if not text:
        return None
    if any(marker in text for marker in _CANCEL_MARKERS):
        return "cancelled"
    return "failed"


def classify_cfd(outputs_rows, exec_status, error, families):
    """逐 CFD 分类。错误列优先：实库存在 status=2 + ErrorCode='1000#Cancelled'。"""
    bad = _error_state(error)
    if bad:
        return bad
    if int(outputs_rows) != 1:
        # 创建期不变量被破坏：0 行 = GUI 载入 NRE 的形态；多行 = 归属不明。
        return "bad_outputs"
    if int(exec_status) == 2:
        return "done" if int(families) >= FAMILY_COUNT else "gaps"
    if int(exec_status) == 1:
        return "running"
    if int(exec_status) == 0:
        return "pending"
    return "unknown"


def classify_synthesis(outputs_rows, exec_status, error):
    bad = _error_state(error)
    if bad:
        return bad
    if int(outputs_rows) != 1:
        return "bad_outputs"
    if int(exec_status) == 2:
        return "done"
    if int(exec_status) == 1:
        return "running"
    if int(exec_status) == 0:
        return "pending"
    return "unknown"


def _aggregate(states, allow_gaps):
    """返回 (status, counts)。聚合优先级见模块 docstring。"""
    counts = Counter(states)
    if counts.get("cancelled"):
        return "cancelled", counts
    if counts.get("failed"):
        return "failed", counts
    if counts.get("bad_outputs"):
        return "failed", counts
    total = len(states)
    if total == 0:
        # 空集合不能判 completed：「0 个对象全部 done」是空真（审计 U6）。
        return "waiting", counts
    if counts.get("done", 0) == total:
        return "completed", counts
    gaps = counts.get("gaps", 0)
    if counts.get("done", 0) + gaps == total and gaps:
        if allow_gaps:
            return "completed_with_gaps", counts
        return "waiting", counts
    return "waiting", counts


def _counts_dict(counts):
    out = {state: int(counts.get(state, 0)) for state in _TARGET_STATES}
    out["total"] = int(sum(counts.values()))
    return out


def _targets_frame(rows, kind, allow_gaps):
    """原始行 → 逐对象 frame 列表（含证据列，便于内网排障）。"""
    targets = []
    if kind == KIND_CFD:
        for row in rows:
            (cid, direction, stability, outputs_rows, exec_status,
             error, families) = (list(row) + [""] * 7)[:7]
            state = classify_cfd(outputs_rows, exec_status, error, families)
            targets.append({
                "id": str(cid), "label": "Direction={}".format(direction),
                "direction": _int_or_none(direction),
                "stability": _int_or_none(stability),
                "outputsRows": _int_or_none(outputs_rows),
                "executionStatus": _int_or_none(exec_status),
                "families": _int_or_none(families),
                "errorCode": str(error or "")[:200],
                "state": state,
            })
    elif kind == KIND_SYNTHESIS:
        for row in rows:
            (wid, name, number, outputs_rows, exec_status, error) = (list(row) + [""] * 6)[:6]
            state = classify_synthesis(outputs_rows, exec_status, error)
            targets.append({
                "id": str(wid), "label": str(name),
                "synthesisNumber": _int_or_none(number),
                "outputsRows": _int_or_none(outputs_rows),
                "executionStatus": _int_or_none(exec_status),
                "errorCode": str(error or "")[:200],
                "state": state,
            })
    else:
        raise ValueError("未知 kind: {!r}".format(kind))
    return targets


def case_status_snapshot(db, site, case=None, query=None):
    """只读：站点/工况下 CFD 与综合对象的建立/完成现状（运行前预检摘要用）。

    与等待器同一套状态解释（classify_cfd/classify_synthesis）：`done` 才算「算完」，
    `ErrorCode` 按 strip 判空（实库算完行是空串，不是 NULL）。站点/工况解析沿用
    `mup_cfd_import._site_and_case` 的口径（多工况必须显式 case，fail-closed），
    编排层不复制第二套站点/工况解析。

    返回 ``{"ok", "reason", "caseId", "caseName", "cfd", "synthesis"}``，其中
    cfd/synthesis = ``{"objects": n, "counts": {...}, "status": ...}``；status 取
    done/running/failed/cancelled/pending/unknown/none（none=库里还没有这类对象）。
    解析或读库失败只作提示（ok=False + reason），不参与 skip/replace 决策。
    """
    q = query if query is not None else _default_query
    try:
        import mup_cfd_import as cfd_io  # 站点/工况解析口径的 owner（写者同款）
        site_info, resolved = cfd_io._site_and_case(db, site, case_selector=case)
    except Exception as exc:  # noqa: BLE001 —— 预检摘要读不到只作提示
        return {"ok": False, "reason": "站点/工况解析失败: {}".format(exc)}
    if not getattr(resolved, "ok", False) or not site_info:
        return {"ok": False,
                "reason": getattr(resolved, "message", "") or "站点/工况解析失败"}
    case_id = str(site_info.get("case_id") or "")
    report = {"ok": True, "reason": "", "caseId": case_id,
              "caseName": str(site_info.get("case_name") or "")}
    for key, kind in (("cfd", KIND_CFD), ("synthesis", KIND_SYNTHESIS)):
        try:
            if kind == KIND_CFD:
                rows = _cfd_targets(q, db, case_id)
            else:
                rows = _synthesis_targets(q, db, case_id, all_rows=True)
        except Exception as exc:  # noqa: BLE001
            report[key] = {"objects": 0, "counts": _counts_dict(Counter()),
                           "status": "error", "reason": str(exc)}
            continue
        targets = _targets_frame(rows, kind, False) if rows else []
        states = [t["state"] for t in targets]
        report[key] = {
            "objects": len(targets),
            "counts": _counts_dict(Counter(states)),
            "status": _aggregate(states, False)[0] if states else "none",
        }
    return report


def _problems(targets, status, allow_gaps):
    """未达成目标的对象（超时/失败报告用）。completed_with_gaps 时 gaps 也进问题清单。"""
    if status == "completed":
        return []
    return [target for target in targets if target["state"] != "done"]


def _reason_text(status, kind, counts, targets, allow_gaps, elapsed):
    label = "CFD" if kind == KIND_CFD else "综合"
    total = counts.get("total", len(targets))
    done = counts.get("done", 0)
    if status == "completed":
        return "{}：全部完成 {}/{}（{:.0f}s）".format(label, done, total, elapsed)
    if status == "completed_with_gaps":
        return "{}：已完成但结果族不齐（--allow-gaps）：{}/{} 齐套，{} 个结果族不齐（{:.0f}s）".format(
            label, done, total, counts.get("gaps", 0), elapsed)
    if status == "cancelled":
        names = [t["label"] for t in targets if t["state"] == "cancelled"]
        return "{}：被取消——{}".format(label, ", ".join(names) or "（无对象明细）")
    if status == "failed":
        bad = [t for t in targets if t["state"] in ("failed", "bad_outputs")]
        bits = []
        for t in bad:
            if t["state"] == "bad_outputs":
                detail = "：输出行={}（应恰 1 行）".format(t.get("outputsRows"))
            elif t.get("errorCode"):
                detail = "：" + t["errorCode"]
            else:
                detail = ""
            bits.append("{}({}{})".format(t["label"], t["state"], detail))
        return "{}：失败——{}".format(label, "; ".join(bits) or "（无对象明细）")
    if status == "timeout":
        pending = ["{}({})".format(t["label"], t["state"]) for t in targets
                   if t["state"] != "done"]
        return "{}：等待超时（{:.0f}s），{}/{} 完成；未完成：{}".format(
            label, elapsed, done, total, ", ".join(pending) or "-")
    if status == "error":
        return "{}：状态查询失败".format(label)
    # waiting
    return "{}：等待中 {}/{} 完成（已等 {:.0f}s）".format(label, done, total, elapsed)


# ---------------------------------------------------------------------------
# 等待器
# ---------------------------------------------------------------------------
class ComputeWaiter(object):
    """DB 状态面等待器。query / clock / sleep 全部可注入（测试零真实 sleep、零真实库）。"""

    def __init__(self, query=None, clock=None, sleep=None):
        self.query = query if query is not None else _default_query
        self._clock = clock if clock is not None else (lambda: time.monotonic())
        self._sleep = sleep if sleep is not None else time.sleep

    def snapshot(self, db, kind, case_token, stability=None, synthesis=None,
                 synthesis_numbers=None, cfd_ids=None, allow_gaps=False):
        """单次只读盘点（不等待）。读库失败返回 status='error' 的 frame，不抛。"""
        started = self._clock()
        frame = {
            "ok": False, "kind": kind, "status": "waiting", "reason": "",
            "db": db, "caseToken": str(case_token or ""), "caseId": None,
            "stability": stability, "synthesis": synthesis,
            "synthesisNumbers": None,
            "elapsedSeconds": 0.0, "pollCount": 0,
            "counts": {}, "targets": [], "problems": [],
        }
        try:
            if synthesis and synthesis_numbers is not None:
                raise WaitInputError("synthesis 与 synthesis_numbers 只能二选一")
            if synthesis_numbers is not None:
                try:
                    synthesis_numbers = [int(n) for n in synthesis_numbers]
                except (TypeError, ValueError):
                    raise WaitInputError(
                        "--synthesis-number 必须是整数列表: {!r}".format(synthesis_numbers))
                frame["synthesisNumbers"] = list(synthesis_numbers)
            if kind not in (KIND_CFD, KIND_SYNTHESIS):
                raise WaitInputError(
                    "未知等待类型 {!r}（只支持 cfd / synthesis）".format(kind))
            case_id = resolve_case_id(self.query, db, case_token)
            frame["caseId"] = case_id
            if kind == KIND_CFD:
                rows = _cfd_targets(self.query, db, case_id, stability=stability,
                                    cfd_ids=cfd_ids)
                if not rows:
                    raise WaitInputError(
                        "Case {} 下没有 CFD 对象（DASCFDObject）{}；"
                        "若这是副本库，真实计算不会写回它——等待没有意义".format(
                            case_id, "（Stability={}）".format(stability)
                            if stability is not None else ""))
                targets = _targets_frame(rows, KIND_CFD, allow_gaps)
            else:
                rows = _synthesis_targets(self.query, db, case_id, synthesis,
                                          numbers=synthesis_numbers)
                if synthesis_numbers is None and len(rows) > 1:
                    names = ", ".join(str(r[1]) for r in rows)
                    raise WaitInputError(
                        "按 {!r} 选中了多个综合（{}）；请用综合 Id 精确指定".format(
                            synthesis, names))
                targets = _targets_frame(rows, KIND_SYNTHESIS, allow_gaps)
                if synthesis_numbers is not None:
                    # 尚未建卡的号 = 还在路上，不是错误；补齐 pending 目标继续等。
                    found = {_int_or_none(r[2]) for r in rows}
                    for number in sorted({int(n) for n in synthesis_numbers} - found):
                        targets.append({
                            "id": "", "label": "综合号 {}（尚未建卡）".format(number),
                            "synthesisNumber": number, "outputsRows": 0,
                            "executionStatus": None, "errorCode": "",
                            "state": "pending",
                        })
            if not targets:
                raise WaitInputError("目标解析结果为空：没有可等待的对象")
        except WaitInputError as exc:
            frame.update(status="error", reason=str(exc))
            return frame
        except Exception as exc:  # noqa: BLE001 —— 读库失败必须定论为 error，不能当作「没算完」继续等
            frame.update(status="error", reason="读库失败: {}".format(exc))
            return frame
        status, counts = _aggregate([t["state"] for t in targets], allow_gaps)
        frame["targets"] = targets
        frame["counts"] = _counts_dict(counts)
        frame["status"] = status
        frame["elapsedSeconds"] = round(self._clock() - started, 3)
        return frame

    def wait(self, db, kind, case_token, stability=None, synthesis=None,
             synthesis_numbers=None, cfd_ids=None,
             timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
             poll_seconds=DEFAULT_POLL_SECONDS, allow_gaps=False,
             once=False, on_event=None):
        """轮询直到终态/超时。

        `once=True`：只盘点一次，不 sleep；用于「现在到底算完没有」的运维检查。
        `on_event(frame)`：状态签名变化时回调（CLI 打进度；异常会被吞掉，
        观察面坏了不能反过来卡住业务等待）。
        """
        started = self._clock()
        deadline = started + max(0.0, float(timeout_seconds))
        polls = 0
        last_sig = None
        while True:
            frame = self.snapshot(db, kind, case_token, stability=stability,
                                  synthesis=synthesis,
                                  synthesis_numbers=synthesis_numbers,
                                  cfd_ids=cfd_ids, allow_gaps=allow_gaps)
            elapsed = self._clock() - started
            frame["elapsedSeconds"] = round(elapsed, 1)
            frame["pollCount"] = polls
            frame["allowGaps"] = bool(allow_gaps)
            status = frame["status"]
            if status in ("completed", "completed_with_gaps"):
                frame["ok"] = (status == "completed") or bool(allow_gaps)
            else:
                frame["ok"] = False
            frame["problems"] = _problems(frame["targets"], status, allow_gaps)
            if status != "error":
                # error 的 reason 由 snapshot 给出（站点不存在/多 Case/无 CFD/读库失败），
                # 不能被通用文案覆盖。
                frame["reason"] = _reason_text(status, kind, frame["counts"],
                                               frame["targets"], allow_gaps, elapsed)
            sig = (status, frame["counts"].get("total"),
                   tuple(sorted((k, v) for k, v in frame["counts"].items())),
                   tuple((t["id"], t["state"]) for t in frame["targets"]))
            if on_event is not None and sig != last_sig:
                try:
                    on_event(frame)
                except Exception:  # noqa: BLE001 —— 进度观察面失败不影响判定
                    pass
                last_sig = sig
            if status in ("completed", "completed_with_gaps", "failed",
                          "cancelled", "error"):
                return frame
            if once:
                return frame
            now = self._clock()
            if now >= deadline:
                frame["status"] = "timeout"
                frame["ok"] = False
                frame["reason"] = _reason_text("timeout", kind, frame["counts"],
                                               frame["targets"], allow_gaps,
                                               self._clock() - started)
                return frame
            # 超时上限是**硬上限**：轮询间隔比剩余时间还长时，不能再多等一整个
            # 周期（否则 --timeout-min 会被 --poll-seconds 放大到 3 倍）。
            sleep_for = min(max(1.0, float(poll_seconds)),
                            max(0.0, deadline - now))
            self._sleep(sleep_for)
            polls += 1


def run_wait(db, kind, case_token, stability=None, synthesis=None,
             synthesis_numbers=None, cfd_ids=None,
             timeout_seconds=DEFAULT_TIMEOUT_SECONDS, poll_seconds=None,
             allow_gaps=False, once=False, on_event=None, waiter=None):
    """编排层入口：Excel 链 / 其它自动化按这个签名注入（测试可传 waiter 替身）。"""
    waiter = waiter if waiter is not None else ComputeWaiter()
    return waiter.wait(
        db=db, kind=kind, case_token=case_token, stability=stability,
        synthesis=synthesis, synthesis_numbers=synthesis_numbers,
        cfd_ids=cfd_ids,
        timeout_seconds=timeout_seconds,
        poll_seconds=(DEFAULT_POLL_SECONDS if poll_seconds is None
                      else float(poll_seconds)),
        allow_gaps=allow_gaps, once=once, on_event=on_event)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_event(frame):
    counts = frame.get("counts") or {}
    total = counts.get("total", 0)
    done = counts.get("done", 0)
    rest = {k: v for k, v in counts.items()
            if k not in ("total", "done") and v}
    print("[wait-{}] {:.0f}s: done {}/{}{} | {}".format(
        frame.get("kind"), frame.get("elapsedSeconds") or 0.0, done, total,
        " " + str(rest) if rest else "", frame.get("reason") or ""), flush=True)


def _build_parser():
    parser = argparse.ArgumentParser(
        description="只读轮询 MUP 数据库，等待 CFD / 综合计算完成（DB 状态面判据）。"
                    "绝不发送/启动计算；生产库仅 SELECT。")
    sub = parser.add_subparsers(dest="kind", required=True)

    def _common(p):
        p.add_argument("--db", required=True, help="目标数据库名（必须是 MUP 实际计算写入的库）")
        p.add_argument("--case", "--site", dest="case", required=True,
                       help="Case GUID 或站点名（站点名下必须恰有 1 个 Case）")
        p.add_argument("--timeout-min", type=float, default=60.0,
                       help="最长等待分钟数（默认 60）")
        p.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS,
                       help="轮询间隔秒（默认 30，最小 1）")
        p.add_argument("--once", action="store_true",
                       help="只盘点一次、不等待（「现在算完没有」）")
        p.add_argument("--json", action="store_true", help="输出 JSON frame")

    cfd = sub.add_parser("cfd", help="等待 Case 下 CFD 计算完成")
    _common(cfd)
    cfd.add_argument("--stability", type=int, default=None,
                     help="只等该热稳定度的 CFD（与综合写者链接口径一致；缺省=全部）")
    cfd.add_argument("--cfd-id", action="append", default=None,
                     help="只等指定 ComputationObject.Id（可重复；缺省=Case 下全部 CFD 对象）")
    cfd.add_argument("--allow-gaps", action="store_true",
                     help="ExecutionStatus=2 但结果族不齐时接受（默认继续等到超时）")

    syn = sub.add_parser("synthesis", help="等待指定综合计算完成")
    _common(syn)
    syn.add_argument("--synthesis", default=None,
                     help="目标综合：名称 / SynthesisNumber / Id")
    syn.add_argument("--synthesis-number", action="append", type=int, default=None,
                     help="目标综合号（可重复；多卡批量等待时用，未建卡的号继续等）")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    kind = args.kind
    if kind == KIND_SYNTHESIS:
        if bool(args.synthesis) == (args.synthesis_number is not None):
            parser.error("synthesis 子命令需要 --synthesis 或 --synthesis-number（二选一；"
                         "从 --synthesis 切换到 --synthesis-number 时必须显式删掉另一个）")
    if not mw.apply_ok(args.db):
        print("[wait-{}] 警告：--db={} 不在副本库白名单（名字应以 _verify/_test/_sandbox "
              "结尾）；本工具只读 SELECT，但请确认这是计算真正写入的库。".format(
                  kind, args.db), file=sys.stderr, flush=True)
    on_event = None if args.json else _print_event
    if not args.json:
        print("[wait-{}] db={} case={!r} timeout={}min poll={}s{}".format(
            kind, args.db, args.case, args.timeout_min, args.poll_seconds,
            " once" if args.once else ""), flush=True)
    try:
        frame = ComputeWaiter().wait(
            db=args.db, kind=kind, case_token=args.case,
            stability=getattr(args, "stability", None),
            synthesis=getattr(args, "synthesis", None),
            synthesis_numbers=getattr(args, "synthesis_number", None),
            cfd_ids=getattr(args, "cfd_id", None),
            timeout_seconds=max(0.0, float(args.timeout_min)) * 60.0,
            poll_seconds=args.poll_seconds,
            allow_gaps=bool(getattr(args, "allow_gaps", False)),
            once=bool(args.once), on_event=on_event)
    except KeyboardInterrupt:
        print("[wait-{}] 已中断（Ctrl-C）".format(kind), file=sys.stderr)
        return EXIT_FAILED
    if args.json:
        print(json.dumps(frame, ensure_ascii=False, indent=2))
    else:
        print("[wait-{}] {} | {}".format(kind, frame.get("status"), frame.get("reason")),
              flush=True)
        bad = [t for t in frame.get("targets") or []
               if t.get("state") in _TERMINAL_BAD]
        for target in bad:
            print("  - {} state={} status={} outputsRows={} families={} error={!r}".format(
                target.get("label"), target.get("state"),
                target.get("executionStatus"), target.get("outputsRows"),
                target.get("families"), target.get("errorCode")), flush=True)
    status = frame.get("status")
    if status in ("completed", "completed_with_gaps"):
        return EXIT_OK
    if status == "error":
        return EXIT_INPUT
    if status in ("failed", "cancelled"):
        return EXIT_FAILED
    # timeout / waiting（--once 时尚未完成）
    return EXIT_TIMEOUT


if __name__ == "__main__":
    sys.exit(main())
