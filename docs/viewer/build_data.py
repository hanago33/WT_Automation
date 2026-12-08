#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the offline documentation bundle for docs/viewer.

Scans this repository's ``docs/`` and ``_recon/`` Markdown files, derives
navigation categories (MUP reverse-engineering first), and writes a single
``docs-data.js`` consumed by ``index.html`` / ``app.js``.

Run manually or through ``启动文档阅读器.bat``:

    py -3.11 docs/viewer/build_data.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = Path(__file__).resolve().with_name("docs-data.js")
VIEWER_DIR = Path(__file__).resolve().parent

MUP_HINTS = (
    "MUP",
    "CFD对象自建",
    "元素配置自定义",
    "业务流顺序依赖审计",
    "内网MUP",
    "内网发送",
    "内网待办",
    "剩余边界",
    "大风场",
    "待办B",
    "本机MUP",
    "综合4",
    "综合发送",
    "综合计算",
    "综合机型",
    "综合详细",
    "自主CFD",
    "计算等待",
)


def _slug(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)
    text = re.sub(r"[`*_]", "", text)
    return re.sub(r"[^\w\u4e00-\u9fa5\-]+", "-", text.lower()).strip("-")


def _title(content: str, filename: str) -> str:
    match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    if match:
        return match.group(1).strip()
    return os.path.splitext(filename)[0].replace("-", " ").replace("_", " ")


def _headings(content: str) -> list[dict]:
    out = []
    for match in re.finditer(r"^(#{2,3})\s+(.+)$", content, re.MULTILINE):
        raw = match.group(2).strip()
        clean = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", raw)
        clean = re.sub(r"[`*_]", "", clean)
        out.append(
            {
                "level": len(match.group(1)),
                "title": clean,
                "raw": raw,
                "anchor": _slug(clean),
            }
        )
    return out


def _tier(rel: str) -> str:
    if rel.startswith("_recon/"):
        return "专题取证"
    if rel.startswith("docs/04-调研与对标/"):
        return "逆向/对标"
    if rel.startswith("docs/00-技术文档/"):
        return "技术文档"
    if rel.startswith("docs/02-会话沉淀/"):
        return "会话沉淀"
    if rel.startswith("docs/05-调试案例/"):
        return "调试案例"
    if rel.startswith("docs/09-规范与手册/"):
        return "规范手册"
    if rel.startswith("docs/07-外部参考资料/"):
        return "外部资料"
    return "工程文档"


def _status(rel: str) -> str:
    if rel.startswith("_recon/"):
        return "待合并"
    return "已归档"


def _is_mup(rel: str, filename: str) -> bool:
    if rel.startswith("_recon/"):
        return True
    if not rel.startswith("docs/04-调研与对标/"):
        return False
    return any(hint in filename or hint in rel for hint in MUP_HINTS)


def _mup_priority(rel: str) -> int:
    name = os.path.basename(rel)
    if "MUP逆向调查总览与导航" in name:
        return 0
    if rel.startswith("_recon/"):
        return 5
    if "MUP原生对标_20261126/00_" in rel:
        return 10
    if "MUP原生对标_20261126/" in rel:
        return 11
    # Host/authorization/protocol series: the "read first" documents.
    if "MUP_CFD宿主化总体判断" in name:
        return 20
    if "MUP_CFD原生求解器入口" in name:
        return 21
    if "MUP_CFD授权模块" in name:
        return 22
    if "MUP_CFD状态与错误码字典" in name:
        return 23
    if "MUP_CFD输入输出协议" in name:
        return 24
    if name.startswith("MUP_CFD_"):
        return 30
    if name.startswith("MUP_") or "MUP" in name:
        return 40
    if "内网" in name or "待办" in name or "闭环" in name:
        return 60
    return 50


def _category_for(rel: str) -> tuple[str, str]:
    """Return (category_id, category_name) for a non-MUP document."""
    parts = rel.split("/")
    if parts[0] == "_recon":
        return "cat_recon", "_recon（未合并专题）"
    if parts[0] != "docs":
        return "cat_other", "其他"
    if len(parts) == 2:
        return "cat_docs_root", "docs 根目录（总索引/单篇）"
    folder = parts[1]
    return "cat_" + _slug(folder).replace("-", "_"), folder


CATEGORY_ORDER = [
    "cat_00_技术文档",
    "cat_01_架构与设计",
    "cat_02_会话沉淀",
    "cat_03_专题记录",
    "cat_04_调研与对标",
    "cat_05_调试案例",
    "cat_06_论文与汇报",
    "cat_07_外部参考资料",
    "cat_08_数据与资产",
    "cat_09_规范与手册",
    "cat_10_发布记录",
    "cat_docs_root",
    "cat_recon",
    "cat_other",
]


def _scan() -> list[dict]:
    docs = []
    seen = set()
    for base_name in ("docs", "_recon"):
        base = ROOT / base_name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            if "viewer" in path.parts or "__pycache__" in path.parts:
                continue
            if any(part.startswith(".") for part in path.relative_to(ROOT).parts):
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                content = path.read_text(encoding="utf-8", errors="replace")
            filename = path.name
            doc_id = "doc_" + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
            docs.append(
                {
                    "id": doc_id,
                    "filename": filename,
                    "rel_path": rel,
                    "title": _title(content, filename),
                    "tier": _tier(rel),
                    "status": _status(rel),
                    "headings": _headings(content),
                    "content": content,
                    "category_id": "",
                    "category_name": "",
                    "_mup": _is_mup(rel, filename),
                }
            )
    return docs


def _build_categories(docs: list[dict]) -> list[dict]:
    mup = [d for d in docs if d["_mup"]]
    mup.sort(key=lambda d: (_mup_priority(d["rel_path"]), d["rel_path"]))

    groups: dict[str, list[dict]] = {}
    for doc in docs:
        if doc["_mup"]:
            continue
        cat_id, cat_name = _category_for(doc["rel_path"])
        doc["category_id"] = cat_id
        doc["category_name"] = cat_name
        groups.setdefault(cat_id, []).append(doc)

    categories = []
    if mup:
        items = []
        for doc in mup:
            doc["category_id"] = "cat_mup"
            doc["category_name"] = "MUP 逆向专题（先读）"
            items.append(doc)
        categories.append(
            {"id": "cat_mup", "name": "MUP 逆向专题（先读）", "items": items}
        )

    ordered_ids = [cid for cid in CATEGORY_ORDER if cid in groups]
    ordered_ids += sorted(cid for cid in groups if cid not in ordered_ids)
    for cat_id in ordered_ids:
        items = sorted(groups[cat_id], key=lambda d: d["rel_path"])
        categories.append(
            {
                "id": cat_id,
                "name": items[0]["category_name"],
                "items": items,
            }
        )
    return categories


def build() -> dict:
    docs = _scan()
    categories = _build_categories(docs)

    doc_map = {}
    order = []
    path_index = {}
    for category in categories:
        nav_items = []
        for doc in category["items"]:
            doc_map[doc["id"]] = {
                key: value for key, value in doc.items() if not key.startswith("_")
            }
            order.append(doc["id"])
            path_index[doc["rel_path"][:-3]] = doc["id"]
            path_index[unquote(doc["rel_path"][:-3])] = doc["id"]
            nav_items.append(
                {
                    "id": doc["id"],
                    "filename": doc["filename"],
                    "rel_path": doc["rel_path"],
                    "title": doc["title"],
                    "tier": doc["tier"],
                    "status": doc["status"],
                }
            )
        category["items"] = nav_items

    workspace = {
        "id": "wt_automation",
        "name": "WT_Automation · MUP 逆向与工程文档",
        "badge": f"{len(order)} 篇",
        "total_docs": len(order),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "categories": categories,
        "docs": doc_map,
        "order": order,
        "path_index": path_index,
    }
    return {
        "generated_at": workspace["generated_at"],
        "total_workspaces": 1,
        "total_documents": len(order),
        "default_workspace": "wt_automation",
        "workspaces": {"wt_automation": workspace},
    }


def main() -> None:
    payload = build()
    js = "/* WT_Automation Documentation Reader - Auto Generated Data Bundle */\n"
    js += "window.DOCS_WORKSPACES = "
    js += json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    js += ";\n"
    OUTPUT.write_text(js, encoding="utf-8")
    ws = payload["workspaces"]["wt_automation"]
    print(
        "Generated {}: {} docs, {} categories, {:.1f} MB".format(
            OUTPUT,
            payload["total_documents"],
            len(ws["categories"]),
            OUTPUT.stat().st_size / 1024 / 1024,
        )
    )


if __name__ == "__main__":
    main()
