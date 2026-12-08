# encoding: utf-8
"""测试专用假 MUP 发送宿主（纯文本 Python 脚本，无第三方依赖）。

行为完全由环境变量驱动（tests/test_mup_send_host.py 经
``host_cmd=[sys.executable, 本脚本]`` 注入）：

  FAKE_EXIT    进程退出码（默认 0）
  FAKE_SLEEP   发出 result 事件后、退出前的睡眠秒数（默认 0；用于超时路径）
  FAKE_RESULT  JSON 字符串，覆盖 result 事件字段（制造事件/退出码不一致等）
  FAKE_EVENTS  JSON 字符串，额外事件列表（在 result 之前发出）

标准事件序列：stage(envSeen/argv) → subject → add → start → result。
批量（MUP_SEND_SUBJECTS）时每个对象一条 subject（带 index/subjectId），result
额外带 subjects[]/elevation/count。
``envSeen`` 只记录「已设置/缺失」布尔标记，绝不回显口令值；``argv`` 回显仅用于
测试断言「口令不进 argv」（假宿主本身不会出现在生产链路）。
"""
import json
import os
import sys
import time

WATCH_KEYS = (
    "MUP_SEND_KIND", "MUP_SEND_DB_CONN", "MUP_SEND_CASE", "MUP_SEND_SUBJECT",
    "MUP_SEND_SUBJECTS",
    "MUP_SEND_LOGIN", "MUP_SEND_MUP_DIR", "MUP_SEND_SETTINGS",
    "MUP_SEND_VAULT_URI", "MUP_SEND_HPC_URL", "MUP_SEND_HPC_LOGIN",
    "MUP_SEND_HPC_PASSWORD", "MUP_SEND_HPC_TEMPLATE", "MUP_SEND_HPC_VERSION",
    "MUP_SEND_HPC_API_MODE", "MUP_SEND_INSECURE_TLS", "MUP_SEND_TIMEOUT_MIN",
    "MUP_SEND_POLL_SEC", "MUP_SEND_NOSUBMIT", "MUP_SEND_EVENTS",
    "MUP_SEND_LOG", "MUP_SEND_PRIORITY",
)


def _emit(events_path, obj):
    line = "EVT " + json.dumps(obj, ensure_ascii=False)
    if events_path:
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    sys.stdout.write(line + "\n")


def main():
    events_path = os.environ.get("MUP_SEND_EVENTS", "")
    result = {"event": "result", "ok": True, "status": "completed",
              "finalStatus": "Completed", "hpcJobId": "fake-job-1",
              "elapsedSec": 0.1, "reason": "success", "exitCode": 0}
    override = os.environ.get("FAKE_RESULT", "")
    if override:
        result.update(json.loads(override))
    stage = {"event": "stage", "ok": True, "name": "assemble",
             "envSeen": {key: bool(os.environ.get(key)) for key in WATCH_KEYS},
             "argv": list(sys.argv)}
    _emit(events_path, stage)
    # 批量（MUP_SEND_SUBJECTS）时逐对象出一条 subject 事件（带 index/subjectId），
    # 与 MupSendHost 的 EmitSubject 同形；单对象保持旧字段不变。
    tokens = [item for item in (os.environ.get("MUP_SEND_SUBJECTS") or "").split(";")
              if item]
    for idx, token in enumerate(tokens):
        _emit(events_path, {"event": "subject", "ok": True, "index": idx,
                            "subjectId": token})
    if not tokens:
        _emit(events_path, {"event": "subject", "ok": True,
                            "subject": os.environ.get("MUP_SEND_SUBJECT", "")})
    _emit(events_path, {"event": "add", "ok": os.environ.get("MUP_SEND_NOSUBMIT") != "1",
                        "controller": "fake-controller"})
    _emit(events_path, {"event": "start", "ok": os.environ.get("MUP_SEND_NOSUBMIT") != "1",
                        "hpcJobId": "fake-job-1"})
    for obj in json.loads(os.environ.get("FAKE_EVENTS") or "[]"):
        _emit(events_path, obj)
    if tokens and "subjects" not in result:
        result["subjects"] = [
            {"index": idx, "subjectId": token, "scope": "cfd",
             "status": 9, "finalStatus": 9, "terminal": True, "progress": 100,
             "hpcJobId": "fake-job-{}".format(idx + 1), "ok": True}
            for idx, token in enumerate(tokens)]
        result["elevation"] = {"hpcJobId": "fake-elev-1", "ok": True,
                              "status": 9, "terminal": True}
        result["count"] = len(tokens)
    _emit(events_path, result)
    time.sleep(float(os.environ.get("FAKE_SLEEP") or 0))
    return int(os.environ.get("FAKE_EXIT") or 0)


if __name__ == "__main__":
    sys.exit(main())
