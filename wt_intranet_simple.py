# encoding: utf-8
"""内网平台初步联调 CLI：单 URL 输入 + 固定结果链接。

用途
----
平台暂时只提供一个 HTTP zip URL、且只接受一个永久下载 URL 时的最小闭环：

    python wt_intranet_simple.py run \
      --server http://10.102.96.20:8770 \
      --key <WT_INTRANET_SIMPLE_KEY> \
      --input-url "https://平台文件服务/xxx.zip?signature=..." \
      --project-name "某风电场"

执行机服务端（``wt_intranet_server.py --simple-key ...``）负责下载/全链/打包；
本工具只调用 ``POST /simple/jobs``，把固定的
``/simple/result.zip?key=...`` 链接打印出来，供人工粘贴给平台。

正式平台接入仍使用 ``POST /api/jobs`` + ``/result`` 的 Bearer 契约；本工具不改变它。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

import wt_intranet_job as job

DEFAULT_SERVER = "http://127.0.0.1:8770"
SIMPLE_KEY_ENV = "WT_INTRANET_SIMPLE_KEY"
TERMINAL = job.TERMINAL_STATUSES


class SimpleClientError(RuntimeError):
    """联调 CLI 的可读错误（服务不可达/返回非预期）。"""


def _with_key(base: str, path: str, key: str) -> str:
    separator = "&" if "?" in path else "?"
    return "{}{}{}key={}".format(
        str(base or "").rstrip("/"), path, separator,
        urllib.parse.quote(str(key or ""), safe=""))


def _request_json(url: str, payload: Optional[dict] = None,
                  timeout: float = 30.0) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=headers,
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, _decode_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, _decode_json(raw)
    except urllib.error.URLError as exc:
        raise SimpleClientError("服务不可达：{}".format(exc.reason)) from exc


def _decode_json(raw: bytes) -> dict:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        text = raw.decode("utf-8", "replace").strip()
        return {"ok": False, "error": text or "服务返回非 JSON"}
    return payload if isinstance(payload, dict) else {
        "ok": False, "error": "服务返回非 JSON 对象"}


def build_payload(args) -> dict:
    payload = {"inputUrl": str(args.input_url or "").strip()}
    if str(args.sha256 or "").strip():
        payload["inputSha256"] = str(args.sha256).strip().lower()
    for attr, key in (
            ("project_name", "projectName"),
            ("site_name", "siteName"),
            ("synthesis_name", "synthesisName"),
            ("idempotency_key", "idempotencyKey")):
        value = str(getattr(args, attr, "") or "").strip()
        if value:
            payload[key] = value
    return payload


def submit(server: str, key: str, payload: dict,
           timeout: float = 30.0) -> dict:
    url = _with_key(server, "/simple/jobs", key)
    status, data = _request_json(url, payload, timeout)
    if status != 202 or not data.get("ok"):
        raise SimpleClientError(
            data.get("error") or "提交失败（HTTP {}）".format(status))
    return data


def get_status(server: str, key: str, task_id: str,
               timeout: float = 30.0) -> dict:
    token = urllib.parse.quote(str(task_id or ""), safe="")
    url = _with_key(server, "/simple/{}/status".format(token), key)
    status, data = _request_json(url, None, timeout)
    if status != 200 or not data.get("ok"):
        raise SimpleClientError(
            data.get("error") or "状态查询失败（HTTP {}）".format(status))
    return data


def wait_for(server: str, key: str, task_id: str,
             interval: float = 10.0, timeout_min: float = 0.0,
             timeout: float = 30.0) -> dict:
    deadline = (time.time() + timeout_min * 60.0) if timeout_min > 0 else None
    last_label = ""
    while True:
        data = get_status(server, key, task_id, timeout=timeout)
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        label = "{} / {}".format(task.get("status") or "", task.get("stage") or "")
        if label != last_label:
            message = str(task.get("message") or "").strip()
            print("[{}] {}{}".format(
                task.get("status") or "?", task.get("stage") or "",
                " - {}".format(message) if message else ""), flush=True)
            last_label = label
        state = str(task.get("status") or "")
        if state in TERMINAL:
            return data
        if deadline is not None and time.time() >= deadline:
            raise SimpleClientError("等待作业完成超时（{} 分钟）".format(timeout_min))
        time.sleep(max(0.2, float(interval or 10.0)))


def _print_links(data: dict) -> None:
    print("固定结果链接（给平台，永久不变）：")
    print("  {}".format(data.get("fixedResultUrl") or "(未返回)"))
    if data.get("taskResultUrl"):
        print("本作业结果链接（调试/追溯）：")
        print("  {}".format(data["taskResultUrl"]))
    if data.get("statusUrl"):
        print("状态查询：")
        print("  {}".format(data["statusUrl"]))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="内网平台初步联调：单 URL 输入 → 固定结果下载链接")
    parser.add_argument("--server", default=DEFAULT_SERVER,
                        help="执行机服务基址（默认 {}）".format(DEFAULT_SERVER))
    parser.add_argument("--key", default=os.environ.get(SIMPLE_KEY_ENV, ""),
                        help="简单联调 key（默认取 {}）".format(SIMPLE_KEY_ENV))
    parser.add_argument("--input-url", required=True,
                        help="平台提供的 HTTP zip 下载 URL")
    parser.add_argument("--sha256", default="", help="输入 zip 的 sha256（可选）")
    parser.add_argument("--project-name", default="", help="项目/站点显示名")
    parser.add_argument("--site-name", default="", help="MUP 站点名覆盖（可选）")
    parser.add_argument("--synthesis-name", default="", help="综合名覆盖（可选）")
    parser.add_argument("--idempotency-key", default="", help="平台侧请求号（可选）")
    parser.add_argument("--wait", action="store_true", help="等待作业终态再退出")
    parser.add_argument("--interval", type=float, default=10.0,
                        help="轮询间隔秒（默认 10）")
    parser.add_argument("--timeout-min", type=float, default=0.0,
                        help="等待超时分钟（0=不超时）")
    parser.add_argument("--http-timeout", type=float, default=30.0,
                        help="单次 HTTP 超时秒（默认 30）")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    args = parser.parse_args(argv)

    key = str(args.key or "").strip()
    if not key:
        parser.error("必须提供 --key 或 {}".format(SIMPLE_KEY_ENV))
    server = str(args.server or "").strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        parser.error("--server 必须是 http:// 或 https:// 基址")
    payload = build_payload(args)
    if not payload.get("inputUrl"):
        parser.error("--input-url 不能为空")

    try:
        submitted = submit(server, key, payload, timeout=args.http_timeout)
        if args.json and not args.wait:
            print(json.dumps(submitted, ensure_ascii=False, indent=2))
        else:
            print("[OK] 已提交 taskId={} status={}".format(
                submitted.get("taskId"), submitted.get("status")))
            print("输入：{}".format(job.redact_url(payload["inputUrl"])))
            _print_links(submitted)
        if not args.wait:
            return 0

        final = wait_for(
            server, key, str(submitted.get("taskId") or ""),
            interval=args.interval, timeout_min=args.timeout_min,
            timeout=args.http_timeout)
        task = final.get("task") if isinstance(final.get("task"), dict) else {}
        state = str(task.get("status") or "")
        if args.json:
            print(json.dumps(final, ensure_ascii=False, indent=2))
        elif state == job.STATUS_SUCCESS:
            print("[OK] 作业完成，平台可以拉取固定链接")
            _print_links(final)
        else:
            print("[FAIL] status={} stage={} error={}".format(
                state, task.get("stage") or "",
                task.get("error") or task.get("message") or ""))
        return 0 if state == job.STATUS_SUCCESS else 1
    except SimpleClientError as exc:
        print("[FAIL] {}".format(exc))
        return 2
    except KeyboardInterrupt:
        print("\n[STOP] 已中断等待；作业仍在执行机继续跑")
        return 130


if __name__ == "__main__":
    sys.exit(main())