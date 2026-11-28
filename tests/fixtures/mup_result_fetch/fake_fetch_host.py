# encoding: utf-8
"""测试专用假 fetch 宿主（纯文本 Python，无第三方依赖）。

行为由环境变量驱动（tests/test_mup_result_fetch.py 经
``host_cmd=[sys.executable, 本脚本]`` 注入）：

  MUP_SEND_FETCH_FILES   分号分隔的 Files.Id 列表
  MUP_SEND_FETCH_OUT     下载目录
  FAKE_FETCH_SPEC        JSON 对象：{fileId: {name, content, size, error, path}}
                         缺省 content = "payload:<fileId>"；给了 size 就补齐/截断；
                         给了 path 就写到该绝对路径（用于越界路径回归）
  FAKE_SLEEP             启动前睡眠秒数（宿主预算/超时回归）
  FAKE_EXIT              强制进程退出码（缺省：全部成功 0，否则 1）

它会真的在 MUP_SEND_FETCH_OUT 写文件，并输出与生产宿主同形状的 EVT：
stage → fetch* → fetch_summary → result。stage 的 envSeen 只记录凭据是否出现，
不回显值。
"""
import json
import os
import sys
import time


def _emit(events_path, obj):
    line = "EVT " + json.dumps(obj, ensure_ascii=False)
    if events_path:
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    sys.stdout.write(line + "\n")


def main():
    events_path = os.environ.get("MUP_SEND_EVENTS", "")
    out_dir = os.environ.get("MUP_SEND_FETCH_OUT", "")
    raw_ids = os.environ.get("MUP_SEND_FETCH_FILES", "")
    ids = [part.strip() for part in raw_ids.replace(",", ";").split(";")
           if part.strip()]
    spec = json.loads(os.environ.get("FAKE_FETCH_SPEC") or "{}")
    time.sleep(float(os.environ.get("FAKE_SLEEP") or 0))

    if os.environ.get("FAKE_ENV_DUMP"):
        try:
            with open(os.environ["FAKE_ENV_DUMP"], "w", encoding="utf-8") as dump_fh:
                json.dump(dict(os.environ), dump_fh)
        except Exception:
            pass

    _emit(events_path, {
        "event": "stage",
        "stage": "fetch",
        "ok": True,
        "envSeen": {
            key: bool(os.environ.get(key)) for key in (
                "MUP_HPC_PW", "MUP_SEND_HPC_PASSWORD", "MUP_SB_CONN",
                "MUP_SEND_CONN", "MUP_SQL_USER", "MUP_SQL_PASSWORD_FILE",
                "SQLCMDPASSWORD", "MUP_SEND_DB_CONN", "MUP_SEND_VAULT_URI",
                "MUP_SEND_SETTINGS", "MUP_FTP_PW", "MUP_FTP_PW_FILE",
                "MUP_SEND_FTP_PASSWORD",
            )
        },
    })

    failed = 0
    for file_id in ids:
        item = spec.get(file_id) or {}
        if item.get("error"):
            _emit(events_path, {
                "event": "fetch", "id": file_id, "size": -1,
                "expectedSize": int(item.get("expectedSize", -1)),
                "remoteStatus": int(item.get("remoteStatus", 0)),
                "sizeOk": False, "error": str(item["error"]),
            })
            failed += 1
            continue
        name = str(item.get("name") or (file_id + ".bin"))
        payload = item.get("content")
        if payload is None:
            payload = "payload:" + file_id
        data = payload.encode("utf-8")
        if "size" in item:
            size = int(item["size"])
            data = (data + b"\0" * max(0, size - len(data)))[:size]
        path = str(item.get("path") or os.path.join(out_dir, name))
        with open(path, "wb") as fh:
            fh.write(data)
        _emit(events_path, {
            "event": "fetch", "id": file_id, "name": name, "path": path,
            "size": len(data), "expectedSize": int(item.get("expectedSize", len(data))),
            "remoteStatus": 0, "sizeOk": True,
        })

    _emit(events_path, {
        "event": "fetch_summary", "requested": len(ids),
        "ok": len(ids) - failed, "failed": failed, "outDir": out_dir,
    })
    exit_code = int(os.environ.get("FAKE_EXIT")
                    or (0 if failed == 0 else 1))
    _emit(events_path, {
        "event": "result", "ok": exit_code == 0,
        "exitCode": exit_code,
        "reason": "success" if exit_code == 0 else "fetch_failed",
        "status": -1, "finalStatus": -1, "hpcJobId": -1, "elapsedSec": 0.1,
        # 供测试断言 fetch 子进程没有拿到 HPC/SQL 凭据来源。
        "envSeen": {
            key: bool(os.environ.get(key)) for key in (
                "MUP_HPC_PW", "MUP_SEND_HPC_PASSWORD", "MUP_SB_CONN",
                "MUP_SEND_CONN", "MUP_SQL_USER", "MUP_SQL_PASSWORD_FILE",
                "SQLCMDPASSWORD", "MUP_SEND_DB_CONN", "MUP_SEND_VAULT_URI",
                "MUP_SEND_SETTINGS", "MUP_FTP_PW", "MUP_FTP_PW_FILE",
                "MUP_SEND_FTP_PASSWORD",
            )
        },
    })
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
