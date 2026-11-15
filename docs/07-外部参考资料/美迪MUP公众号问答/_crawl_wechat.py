#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性抓取脚本：美迪（Meteodyn）微信公众号合集「WT软件问答」→ Markdown。

流程：
  1) mp.appmsgalbum 列表接口分页拉全合集（msgid/itemidx/title/url/create_time）；
  2) 启动（或复用）有界面的 Chrome（--remote-debugging-port=9333，临时 profile）；
  3) 先打开一次合集页种 poc_sid cookie，再逐篇经 _cdp_fetch.js 取 #js_content；
  4) bs4 转 Markdown，图片下载到 assets/第NN期/（总量 50MB、单图 3MB 上限，超限保留原始 URL）；
  5) 写 _crawl_manifest.json 与 README.md。

用法（在脚本所在目录执行）：
  python _crawl_wechat.py              # 全量；若 manifest 已存在则续抓（跳过已 ok 的篇目）
  python _crawl_wechat.py --fresh      # 忽略已有 manifest 全量重抓
  python _crawl_wechat.py --limit 1    # 只抓前 N 篇（冒烟）

约束：不登录、不输账号、不绕过验证码/风控；页面出现「环境异常/验证」即停，记录后退出。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
BIZ = "MzIyMzk1MjI1OQ=="
ALBUM_ID = "2728406822268747778"
ALBUM_NAME = "WT软件问答"
ALBUM_PAGE_URL = (
    "https://mp.weixin.qq.com/mp/appmsgalbum?__biz="
    + urllib.parse.quote(BIZ, safe="")
    + "&album_id=" + ALBUM_ID
)
CDP_PORT = 9333
PROFILE_DIR = Path(tempfile.gettempdir()) / "chrprof_meidi"
CHROME_CANDIDATES = [
    r"C:/Program Files/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
]
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
TOTAL_BUDGET = 50 * 1024 * 1024  # 图片总下载上限
PER_IMG_MAX = 3 * 1024 * 1024    # 单图上限
ENV_MARKERS = ("环境异常", "完成验证", "操作频繁", "未知错误")
CRAWL_DATE_TODAY = datetime.now().strftime("%Y-%m-%d")
EXT_MAP = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "gif": "gif",
           "webp": "webp", "svg+xml": "svg", "svg": "svg"}

_WS = re.compile(r"[ \t\r\n\f\v]+")
_BLOCKY = ("p", "section", "div", "ul", "ol", "table", "blockquote",
           "h1", "h2", "h3", "h4", "h5", "h6", "figure", "pre")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- 合集列表

def fetch_album_list() -> list[dict]:
    """appmsgalbum 接口分页拉全合集；返回按接口顺序排列的文章元数据。"""
    arts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    cursor: tuple[str, str] | None = None
    while True:
        params = {"action": "getalbum", "__biz": BIZ, "album_id": ALBUM_ID,
                  "count": "20", "f": "json"}
        if cursor:
            params["begin_msgid"], params["begin_itemidx"] = cursor
        url = "https://mp.weixin.qq.com/mp/appmsgalbum?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        resp = data.get("getalbum_resp", {})
        lst = resp.get("article_list", [])
        fresh = 0
        for a in lst:
            key = (a["msgid"], a["itemidx"])
            if key in seen:
                continue
            seen.add(key)
            arts.append({
                "msgid": a["msgid"],
                "itemidx": a["itemidx"],
                "title": a["title"],
                "url": a["url"].replace("http://", "https://", 1),
                "create_time": int(a["create_time"]),
            })
            fresh += 1
        if resp.get("continue_flag") != "1" or fresh == 0 or not lst:
            break
        cursor = (lst[-1]["msgid"], lst[-1]["itemidx"])
        time.sleep(2)
    return arts


def issue_slug(title: str) -> tuple[str, str, str]:
    """从标题提取期号。返回 (两位期号, 展示名, 文件名)；目录篇没有「第N期」。"""
    m = re.search(r"第(\d+)期", title)
    if m:
        nn = f"{int(m.group(1)):02d}"
        return nn, f"第 {int(m.group(1)):02d} 期", f"第{nn}期.md"
    return "00", "目录（1-20期）", "第00期_目录_1-20期.md"


# ---------------------------------------------------------------- Chrome / CDP

def cdp_alive() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=3):
            return True
    except Exception:
        return False


def ensure_chrome() -> subprocess.Popen | None:
    """端口已被占用则复用；否则用临时 profile 启动有界面 Chrome。"""
    if cdp_alive():
        log(f"CDP 端口 {CDP_PORT} 已有 Chrome，直接复用")
        return None
    exe = next((c for c in CHROME_CANDIDATES if Path(c).exists()), None)
    if not exe:
        raise RuntimeError("未找到 Chrome，请安装或检查 CHROME_CANDIDATES")
    args = [
        exe,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "about:blank",
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        if cdp_alive():
            log(f"Chrome 已启动（pid={proc.pid}，profile={PROFILE_DIR}）")
            return proc
        time.sleep(0.5)
    raise RuntimeError("Chrome CDP 端口未就绪")


def run_cdp(mode: str, url: str, ms: int | None = None) -> tuple[int, dict]:
    """调 _cdp_fetch.js；返回 (退出码, JSON)。"""
    cmd = ["node", str(HERE / "_cdp_fetch.js"), mode, url]
    if ms:
        cmd.append(str(ms))
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return 1, {"ok": False, "error": "node subprocess timeout"}
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    try:
        data = json.loads(out.splitlines()[-1])
    except Exception:
        data = {"ok": False, "error": f"node exit {p.returncode}: {out[:200] or err[:300]}"}
    return p.returncode, data


def is_env_block(data: dict) -> bool:
    """页面是否命中风控/验证标记。"""
    text = (data.get("suspect") or "") + (data.get("error") or "")
    return any(m in text for m in ENV_MARKERS)


# ---------------------------------------------------------------- HTML → Markdown

def _inline(el) -> str:
    """行内渲染：文本/加粗/斜体/链接/换行；图片与嵌套列表交给块级处理。"""
    if isinstance(el, NavigableString):
        return _WS.sub(" ", str(el))
    if not isinstance(el, Tag):
        return ""
    name = el.name.lower()
    if name in ("script", "style", "svg", "iframe", "ul", "ol"):
        return ""
    if name == "br":
        return "\n"
    if name in ("strong", "b"):
        inner = "".join(_inline(c) for c in el.children).strip()
        return f"**{inner}**" if inner else ""
    if name in ("em", "i"):
        inner = "".join(_inline(c) for c in el.children).strip()
        return f"*{inner}*" if inner else ""
    if name == "a":
        inner = "".join(_inline(c) for c in el.children).strip()
        href = (el.get("href") or "").strip()
        if not inner:
            return ""
        if href.startswith(("http://", "https://")):
            return f"[{inner}]({href})"
        return inner
    if name == "img":
        return ""
    return "".join(_inline(c) for c in el.children)


def _norm_img_url(src: str) -> str:
    """补全协议并去掉懒加载序号片段，保证文内 URL 与下载清单一致。"""
    src = (src or "").strip()
    if src.startswith("//"):
        src = "https:" + src
    return re.sub(r"#imgIndex=\d+$", "", src)


def _para(el: Tag) -> str:
    """块内行内内容 → 段落文本（保留 <br> 换行）。"""
    raw = "".join(_inline(c) for c in el.children)
    lines = [_WS.sub(" ", ln).strip() for ln in raw.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _all_bold(el: Tag) -> bool:
    """段落所有非空文本是否都包在 strong/b 里。"""
    for s in el.find_all(string=True):
        if not _WS.sub("", str(s)):
            continue
        a, ok = s.parent, False
        while a is not None and a is not el:
            if getattr(a, "name", "") in ("strong", "b"):
                ok = True
                break
            a = a.parent
        if not ok:
            return False
    return bool(el.find(["strong", "b"]))


def _list_md(el: Tag, out: list, ordered: bool, depth: int = 0, imgs: list | None = None) -> None:
    pad = "  " * depth
    lines: list[str] = []
    idx = 0
    for li in el.find_all("li", recursive=False):
        idx += 1
        txt = _para(li)
        if txt:
            lines.append(f"{pad}{'- ' if not ordered else f'{idx}. '}{txt}")
        for im in li.find_all("img"):
            src = _norm_img_url(im.get("data-src") or im.get("src") or "")
            if src:
                if imgs is not None:
                    imgs.append(src)
                lines.append(f"{pad}  ![图片]({src})")
        for c in li.children:
            if isinstance(c, Tag) and c.name in ("ul", "ol"):
                _list_md(c, lines, c.name == "ol", depth + 1, imgs)
    if lines:
        out.append("\n".join(lines))


def _table_md(el: Tag, out: list) -> None:
    rows: list[list[str]] = []
    for tr in el.find_all("tr"):
        cells = ["".join(_inline(c) for c in td.children).replace("|", "\\|").strip()
                 for td in tr.find_all(["td", "th"])]
        cells = [_WS.sub(" ", c) for c in cells]
        rows.append(cells)
    rows = [r for r in rows if any(r)]
    if not rows:
        return
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out.append("| " + " | ".join(rows[0]) + " |")
    out.append("|" + "---|" * width)
    for r in rows[1:]:
        out.append("| " + " | ".join(r) + " |")


def _walk(container: Tag, out: list, imgs: list) -> None:
    """块级遍历：段落/标题/列表/表格/引用/图片 → Markdown 块序列。"""
    for el in container.children:
        if isinstance(el, NavigableString):
            txt = _WS.sub(" ", str(el)).strip()
            if txt:
                out.append(txt)
            continue
        if not isinstance(el, Tag):
            continue
        name = el.name.lower()
        if name in ("script", "style", "svg", "iframe"):
            continue
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            txt = "".join(_inline(c) for c in el.children).strip()
            if txt:
                out.append("#" * int(name[1]) + " " + txt)
            continue
        if name == "img":
            src = _norm_img_url(el.get("data-src") or el.get("src") or "")
            if src:
                imgs.append(src)
                out.append(f"![图片]({src})")
            continue
        if name in ("ul", "ol"):
            _list_md(el, out, name == "ol", imgs=imgs)
            continue
        if name == "table":
            _table_md(el, out)
            continue
        if name == "blockquote":
            inner: list[str] = []
            _walk(el, inner, imgs)
            quoted = "\n".join("> " + ln.strip() for ln in "\n".join(inner).split("\n") if ln.strip())
            if quoted:
                out.append(quoted)
            continue
        if name == "hr":
            out.append("---")
            continue
        if name == "pre":
            code = el.get_text().strip()
            if code:
                out.append("```\n" + code + "\n```")
            continue
        if name in ("figure", "center"):
            _walk(el, out, imgs)
            continue
        # p / section / div / span / 其他：含块级子元素或图片则递归，否则当段落
        if el.find(_BLOCKY) or el.find("img"):
            _walk(el, out, imgs)
            continue
        txt = _para(el)
        if not txt:
            continue
        # 原文整段加粗的短行视为小标题（微信问答的问题行惯例），保留结构层级
        if _all_bold(el) and "\n" not in txt and len(txt) <= 60:
            out.append("## " + txt.replace("**", ""))
        else:
            out.append(txt)


def html_to_markdown(html: str) -> tuple[str, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[str] = []
    imgs: list[str] = []
    _walk(soup, out, imgs)
    md = "\n\n".join(b for b in out if b.strip())
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md, imgs


# ---------------------------------------------------------------- 图片

def guess_ext(url: str, ctype: str = "") -> str:
    m = re.search(r"wx_fmt=([a-zA-Z0-9+]+)", url)
    if m:
        return EXT_MAP.get(m.group(1).lower(), "bin")
    for frag, ext in (("jpeg", "jpg"), ("jpg", "jpg"), ("png", "png"),
                      ("gif", "gif"), ("webp", "webp"), ("svg", "svg")):
        if frag in ctype:
            return ext
    return "bin"


def download_image(url: str, dest: Path) -> tuple[int | None, str, str]:
    """流式下载单图，超单图上限即放弃。返回 (字节数|None, Content-Type, 失败原因)。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://mp.weixin.qq.com/"})
    with urllib.request.urlopen(req, timeout=30) as r:
        ctype = r.headers.get("Content-Type", "")
        buf = b""
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > PER_IMG_MAX:
                return None, ctype, "single_image_over_3mb"
    dest.write_bytes(buf)
    return len(buf), ctype, ""


def resolve_images(md: str, imgs: list[str], nn: str, assets_root: Path, state: dict) -> tuple[str, dict]:
    """下载imgs（去重、限额），把 md 里的原始 URL 换成本地相对路径；返回 (md, 统计)。"""
    uniq: list[str] = []
    for u in imgs:
        if u.startswith("//"):
            u = "https:" + u
        if u and u not in uniq:
            uniq.append(u)
    stat = {"unique": len(uniq), "downloaded": 0, "remote_only": 0,
            "bytes": 0, "remote_detail": []}
    local_map: dict[str, str] = {}
    for i, u in enumerate(uniq, 1):
        if state["bytes"] >= TOTAL_BUDGET:
            stat["remote_only"] += 1
            stat["remote_detail"].append({"url": u, "reason": "total_budget_exhausted"})
            continue
        dest_dir = assets_root / f"第{nn}期"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"img_{i:02d}.{guess_ext(u)}"
        try:
            n, ctype, reason = download_image(u, dest)
        except Exception as e:  # noqa: BLE001 单图失败不拖垮整篇
            n, reason = None, f"error: {e}"
        if n:
            state["bytes"] += n
            stat["bytes"] += n
            stat["downloaded"] += 1
            local_map[u] = f"assets/第{nn}期/{dest.name}"
        else:
            stat["remote_only"] += 1
            stat["remote_detail"].append({"url": u, "reason": reason or "unknown"})
            if dest.exists():
                dest.unlink()
        time.sleep(0.3)
    for u, loc in local_map.items():
        md = md.replace(f"]({u})", f"]({loc})")
    return md, stat


# ---------------------------------------------------------------- 主流程

def norm_date(s: str, create_time: int) -> str:
    s = (s or "").strip()
    m = re.search(r"(\d{4})[年\-/.](\d{1,2})[月\-/.](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if create_time:
        return datetime.fromtimestamp(create_time).strftime("%Y-%m-%d")
    return s or "未知"


def write_readme(out_dir: Path, manifest: dict) -> None:
    lines = [
        f"# 美迪（Meteodyn）微信公众号「{ALBUM_NAME}」合集归档",
        "",
        f"> 来源：微信公众号合集 [{ALBUM_NAME}]({ALBUM_PAGE_URL})"
        f"（__biz={BIZ}，album_id={ALBUM_ID}）。",
        f"> 抓取日期：{manifest['crawl']['finished_at'][:10]}；"
        f"共 {len(manifest['articles'])} 篇"
        "（第 1–23 期 + 一篇「1-20期目录」索引文，即合集全部 24 篇）。",
        "> 仅作内部技术参考，版权归原作者。",
        "",
        "## 抓取与转写说明",
        "",
        "- 目录来自 mp.appmsgalbum 接口；正文经有界面 Chrome + CDP 抓取，"
        "脚本见本目录 `_crawl_wechat.py` / `_cdp_fetch.js`，清单见 `_crawl_manifest.json`。",
        "- 每篇文件头部标注原文链接、发布时间与作者；图片下载至 `assets/第NN期/`，"
        "总量上限 50MB、单图 3MB，超限或下载失败的图片保留原始绝对 URL。",
        "- 图片本地化结果：下载 "
        f"{manifest['crawl'].get('images_downloaded_total', 0)} 张"
        f"（{manifest['crawl'].get('download_bytes_total', 0) / 1048576:.1f} MB）；"
        f"{manifest['crawl'].get('images_remote_only_total', 0)} 张因 50MB 总量上限"
        "或下载失败保留原始 URL（逐张原因见 `_crawl_manifest.json`）。",
        "- 转写约定：原文「整段加粗的短行」（多为每期的问题行）按 `##` 小标题转写，"
        "其余尽量保留原始结构（段落 / 列表 / 表格 / 链接 / 图片）。",
        "- 文件命名：标题含「第N期」的按 `第NN期.md`；合集内的目录索引篇为 `第00期_目录_1-20期.md`。",
        "",
        "## 索引",
        "",
        "| 期号 | 标题 | 发布日期 | 原文 | 本地文件 | 状态 |",
        "|---|---|---|---|---|---|",
    ]
    for a in manifest["articles"]:
        _, label, _ = issue_slug(a["title"])
        status = "ok" if a["status"] == "ok" else f"失败（{a['status'].split(':', 1)[-1][:30]}）"
        # f-string 表达式内不能有反斜杠（PEP 701 之前的限制，3.11 会报 SyntaxError），
        # 先算好再拼。
        escaped_title = a["title"].replace("|", "\\|")
        lines.append(
            f"| {label} | {escaped_title} | {a['create_date']} "
            f"| [原文]({a['url']}) | [{a['file']}]({a['file']}) | {status} |"
        )
    if manifest["crawl"].get("stopped_reason"):
        lines += ["", f"> ⚠️ 抓取提前终止：{manifest['crawl']['stopped_reason']}"]
    (out_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=0, help="只抓前 N 篇（0=全部）")
    ap.add_argument("--fresh", action="store_true", help="忽略已有 manifest 全量重抓")
    ap.add_argument("--keep-chrome", action="store_true", help="结束后不关 Chrome（调试用）")
    args = ap.parse_args()

    out_dir = HERE
    assets_root = out_dir / "assets"
    manifest_path = out_dir / "_crawl_manifest.json"

    manifest: dict = {"album": {"biz": BIZ, "album_id": ALBUM_ID, "name": ALBUM_NAME,
                                "page_url": ALBUM_PAGE_URL},
                      "crawl": {"started_at": datetime.now().isoformat(timespec="seconds"),
                                "method": "album list API + headed Chrome CDP (_cdp_fetch.js) + bs4",
                                "image_policy": {"total_budget_bytes": TOTAL_BUDGET,
                                                 "per_image_max_bytes": PER_IMG_MAX},
                                "notes": []},
                      "articles": []}
    done_keys: set[tuple[str, str]] = set()
    if manifest_path.exists() and not args.fresh:
        old = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["articles"] = old.get("articles", [])
        manifest["crawl"]["notes"] += old.get("crawl", {}).get("notes", [])
        done_keys = {(a["msgid"], a["itemidx"]) for a in manifest["articles"]
                     if a.get("status") == "ok"}
        log(f"续抓模式：已有 {len(done_keys)} 篇 ok，跳过重抓")
    state = {"bytes": sum(a.get("download_bytes", 0) for a in manifest["articles"])}

    log("拉取合集列表 …")
    arts = fetch_album_list()
    log(f"合集共 {len(arts)} 篇")
    if args.limit:
        arts = arts[:args.limit]
        log(f"--limit {args.limit}：本次处理前 {len(arts)} 篇")
    if len(arts) < 24:
        manifest["crawl"]["notes"].append(
            f"列表接口仅返回 {len(arts)} 篇（预期 24），请核对。")

    chrome = ensure_chrome()
    stopped_reason = None
    try:
        # 先打开一次合集页，种 poc_sid cookie（必须先于文章页）
        code, data = run_cdp("open", ALBUM_PAGE_URL, 8000)
        if code != 0:
            raise RuntimeError(f"打开合集页失败：{data.get('error')}")
        log(f"合集页已打开，cookie 已种：{data.get('final_url', '')[:60]}")

        for i, a in enumerate(arts, 1):
            key = (a["msgid"], a["itemidx"])
            nn, _, fname = issue_slug(a["title"])
            prior = next((x for x in manifest["articles"]
                          if (x["msgid"], x["itemidx"]) == key), None)
            if key in done_keys and prior:
                log(f"[{i}/{len(arts)}] {fname} 已 ok，跳过")
                continue
            log(f"[{i}/{len(arts)}] 抓取 {fname}：{a['title'][:40]}")

            code, data = run_cdp("fetch", a["url"], 25000)
            if code != 0 and not is_env_block(data):
                time.sleep(3)
                code, data = run_cdp("fetch", a["url"], 25000)

            rec = {"msgid": a["msgid"], "itemidx": a["itemidx"], "title": a["title"],
                   "url": a["url"], "create_time": a["create_time"],
                   "create_date": datetime.fromtimestamp(a["create_time"]).strftime("%Y-%m-%d"),
                   "issue": nn, "file": fname, "status": "ok",
                   "html_chars": 0, "content_chars": 0, "publish_time": "",
                   "account": "", "author": "",
                   "image_count": 0, "images_downloaded": 0, "images_remote_only": 0,
                   "download_bytes": 0}
            if prior:
                manifest["articles"].remove(prior)

            if code != 0:
                if is_env_block(data):
                    stopped_reason = (
                        f"第 {nn} 期（msgid={a['msgid']}）命中风控/验证页："
                        f"{(data.get('suspect') or data.get('error') or '')[:120]}")
                    rec["status"] = "failed:env_blocked"
                    rec["error"] = data.get("suspect") or data.get("error") or ""
                    manifest["articles"].append(rec)
                    break
                rec["status"] = "failed:no_content"
                rec["error"] = (data.get("suspect") or data.get("error") or "")[:300]
                manifest["articles"].append(rec)
                log(f"    ✗ 失败：{rec['error'][:100]}")
                continue

            html = data.get("html", "")
            rec["html_chars"] = len(html)
            rec["publish_time"] = data.get("publish_time", "")
            rec["account"] = data.get("account", "")
            rec["author"] = data.get("author", "") or data.get("account", "")
            md, imgs = html_to_markdown(html)
            md, istat = resolve_images(md, imgs, nn, assets_root, state)
            rec["image_count"] = istat["unique"]
            rec["images_downloaded"] = istat["downloaded"]
            rec["images_remote_only"] = istat["remote_only"]
            rec["download_bytes"] = istat["bytes"]
            if istat["remote_detail"]:
                rec["images_remote_detail"] = istat["remote_detail"]

            pub_date = norm_date(rec["publish_time"], rec["create_time"])
            issue_label = "目录（1-20期）" if nn == "00" else f"第 {int(nn)} 期"
            header = [
                f"> 来源：美迪（Meteodyn）微信公众号「{ALBUM_NAME}」{issue_label}",
                f"> 原文：{rec['url']}",
                f"> 发布：{pub_date} ｜ 作者：{rec['author'] or '美迪'}",
                f"> 抓取：{CRAWL_DATE_TODAY}；仅作内部技术参考，版权归原作者。",
            ]
            doc = "\n".join(header) + "\n\n# " + rec["title"] + "\n\n" + md + "\n"
            (out_dir / fname).write_text(doc, encoding="utf-8")
            rec["content_chars"] = len(md)
            manifest["articles"].append(rec)
            log(f"    ✓ 正文 {len(md)} 字符，图片 {istat['downloaded']}/{istat['unique']}，"
                f"{istat['bytes'] / 1024:.0f} KB")
            time.sleep(2.2)  # 每篇之间 ≥2 秒
    finally:
        if chrome and not args.keep_chrome:
            chrome.terminate()
            try:
                chrome.wait(timeout=10)
                log("Chrome 已关闭")
            except Exception:
                chrome.kill()

    manifest["articles"].sort(key=lambda x: (x.get("create_time", 0)))
    manifest["crawl"]["finished_at"] = datetime.now().isoformat(timespec="seconds")
    manifest["crawl"]["stopped_reason"] = stopped_reason
    manifest["crawl"]["images_downloaded_total"] = sum(
        a.get("images_downloaded", 0) for a in manifest["articles"])
    manifest["crawl"]["images_remote_only_total"] = sum(
        a.get("images_remote_only", 0) for a in manifest["articles"])
    manifest["crawl"]["download_bytes_total"] = state["bytes"]
    manifest["album"]["expected_count"] = 24
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    write_readme(out_dir, manifest)

    ok_n = sum(1 for a in manifest["articles"] if a.get("status") == "ok")
    log(f"完成：ok {ok_n}/{len(manifest['articles'])}；"
        f"图片 {manifest['crawl']['images_downloaded_total']} 张 "
        f"({state['bytes'] / 1024 / 1024:.1f} MB)，remote_only "
        f"{manifest['crawl']['images_remote_only_total']}")
    if stopped_reason:
        log(f"⚠️ 提前终止：{stopped_reason}")
    return 0 if ok_n == len(manifest["articles"]) else 2


if __name__ == "__main__":
    sys.exit(main())
