# encoding: utf-8
"""资料库地形文件 → 本地高程采样参考 tif（**只读**，不参与挂载）。

解决的问题
----------
零综合首种子（`--seed`）要求每个 mast/turbine 元素都有地面高程，PCM 键源
（`Elements.PersistentComputationModel`）才建得出来。生成工作簿时，机位高程只能
从**本地地形 tif 像元**采样；地形如果只挂了资料库条目（GeoData），离线生成器
读不到像元——即使条目背后其实是 vault 里的 tif 文件。

本模块把「资料库文件条目」解析成 vault 相对路径，按只读方式取回本地缓存，
交给工作簿生成器**仅用于高程采样**：

* 不改挂载计划（站点仍挂 GeoData 条目）；
* 不写数据库、不写 vault、不动原文件；
* `[在线]`（OGC 流）没有可下载文件，明确报错，不猜高程。

缓存与校验
----------
缓存目录由调用方指定（GUI 用 `<项目>/.elevation_refs`）。文件名=`Files.Id` +
原名，落盘后按 `Files.Size` 与 `Files.Hash`（16 字节 MD5）校验；校验通过写
sidecar（size/md5/mtime），下次复用不再重算大文件 MD5。size/hash 任一不符
一律删缓存并失败（fail-closed）。

凭据
----
FTP 口令只经 `MUP_FTP_PW` / `MUP_FTP_PW_FILE`（`mup_vault_write` 同一口径）；
本模块从不打印口令，也不接受 argv 里的口令。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

import mup_environment_library as mel
import mup_vault_write as mvw
import mup_weather_import as mw

__all__ = [
    "ElevationRefError",
    "TerrainFileRef",
    "resolve_file_refs",
    "ensure_cached",
    "prepare_elevation_refs",
    "cache_path",
]

NATURE_TERRAIN = mel.NATURE_TERRAIN


class ElevationRefError(RuntimeError):
    """资料库地形取回/校验失败（保留逐条错误面）。"""

    def __init__(self, message: str, errors: Optional[list[str]] = None):
        super().__init__(message)
        self.errors = list(errors or [])


@dataclass(frozen=True)
class TerrainFileRef:
    """一条可下载的地形文件条目（GeoData[文件] → Files）。"""

    selector: str          # 用户选择/标题（用于日志）
    title: str             # GeoData.Title
    file_id: str
    rel_path: str          # dbo.Files.Path（vault 相对路径）
    size: int
    md5_hex: str           # 空 = 库里没有 Hash（只校 size）

    def describe(self) -> dict[str, Any]:
        return {"selector": self.selector, "title": self.title,
                "file_id": self.file_id, "path": self.rel_path,
                "size": int(self.size),
                "md5": self.md5_hex or None}


def _file_meta(db: str, file_id: str) -> tuple[str, int, str]:
    """Files 行 → (Path, Size, Hash hex)。读不到/残缺就抛 ElevationRefError。"""
    text = str(file_id or "").strip()
    if not text:
        raise ElevationRefError("GeoData 条目的 File_Id 为空")
    rows = mw._query_rows(
        db,
        "SELECT ISNULL(CONVERT(varchar(1024), Path),''), "
        "ISNULL(CAST(Size AS bigint),0), "
        "ISNULL(CONVERT(varchar(64), Hash, 2),'') "
        "FROM dbo.Files WHERE Id=" + mw._sql_literal(text) + ";")
    if not rows:
        raise ElevationRefError("dbo.Files 找不到 Id={}（登记已失效）".format(text))
    row = list(rows[0]) + ["", "0", ""]
    rel_path = str(row[0] or "").strip()
    try:
        size = int(str(row[1] or "0").strip() or "0")
    except (TypeError, ValueError):
        size = 0
    md5_hex = str(row[2] or "").strip()
    if not rel_path:
        raise ElevationRefError("dbo.Files.Path 为空（无法定位 vault 文件）")
    if size <= 0:
        # Size 为空/0 时仍可下载，但无法做大小对账；宁可拒绝，避免把空壳当真光栅。
        raise ElevationRefError("dbo.Files.Size 为空/0（无法校验取回字节）")
    if md5_hex and len(md5_hex) != 32:
        # Files.Hash 口径是 16 字节 MD5（32 hex）；其它长度不是本口径，不猜。
        md5_hex = ""
    return rel_path, size, md5_hex


def resolve_file_refs(db: str, selectors: Iterable[str],
                      nature: int = NATURE_TERRAIN
                      ) -> tuple[list[TerrainFileRef], list[str]]:
    """选择器（GeoData Id/Title）→ 可下载文件引用；不可下载的逐条给原因。

    在线流（OGC）没有文件字节，返回明确错误，不静默跳过。
    """
    refs: list[TerrainFileRef] = []
    errors: list[str] = []
    for raw in selectors or []:
        selector = str(raw or "").strip()
        if not selector:
            continue
        try:
            entry = mel.resolve_entry(db, selector, nature)
        except Exception as exc:  # noqa: BLE001 —— 库不可达/不存在/多义都要可读
            errors.append("资料库条目「{}」：{}".format(selector, exc))
            continue
        title = str(getattr(entry, "title", "") or selector)
        kind = str(getattr(entry, "kind", "") or "")
        if kind == "ogc":
            errors.append(
                "资料库条目「{}」是在线流（OGC），没有可下载的 tif，无法采样地面高程"
                .format(title))
            continue
        if kind != "file":
            errors.append(
                "资料库条目「{}」没有文件来源（kind={}），无法取回 tif"
                .format(title, kind or "unknown"))
            continue
        file_id = str(getattr(entry, "file_id", "") or "")
        try:
            rel_path, size, md5_hex = _file_meta(db, file_id)
        except Exception as exc:  # noqa: BLE001
            errors.append("资料库条目「{}」：{}".format(title, exc))
            continue
        refs.append(TerrainFileRef(
            selector=selector, title=title, file_id=file_id,
            rel_path=rel_path, size=size, md5_hex=md5_hex))
    return refs, errors


def cache_path(cache_dir, ref: TerrainFileRef) -> Path:
    """缓存文件名 = Files.Id + 原文件名（只取 basename，去掉路径分隔符）。"""
    base = os.path.basename(str(ref.rel_path).replace("\\", "/")) or "terrain.tif"
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in base)
    return Path(cache_dir) / "{}_{}".format(ref.file_id, safe)


def _md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest().upper()


def _sidecar_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".json")


def _write_sidecar(dest: Path, ref: TerrainFileRef, md5_hex: str) -> None:
    payload = {"file_id": ref.file_id, "size": int(ref.size),
               "md5": md5_hex, "mtime_ns": dest.stat().st_mtime_ns}
    try:
        _sidecar_path(dest).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # sidecar 只是复用加速；写不了不影响本次已校验的缓存。
        pass


def _cached_ok(dest: Path, ref: TerrainFileRef) -> bool:
    """缓存是否仍可直接复用；不确定就重算 MD5，绝不把坏字节交给采样器。"""
    try:
        stat = dest.stat()
    except OSError:
        return False
    if not dest.is_file() or int(stat.st_size) != int(ref.size):
        return False
    try:
        side = json.loads(_sidecar_path(dest).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 无 sidecar/损坏都走完整校验
        side = {}
    if (side.get("file_id") == ref.file_id
            and int(side.get("size") or -1) == int(ref.size)
            and int(side.get("mtime_ns") or -1) == int(stat.st_mtime_ns)
            and (not ref.md5_hex
                 or str(side.get("md5") or "").upper() == ref.md5_hex.upper())):
        return True
    actual = _md5_file(dest)
    if ref.md5_hex and actual != ref.md5_hex.upper():
        return False
    _write_sidecar(dest, ref, actual)
    return True


def ensure_cached(ref: TerrainFileRef, backend, cache_dir) -> tuple[Path, bool]:
    """确保缓存存在且通过校验；返回 (路径, 是否本次下载)。"""
    dest = cache_path(cache_dir, ref)
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    if dest.is_file() and _cached_ok(dest, ref):
        return dest, False
    try:
        backend.read_to_file(ref.rel_path, str(dest))
    except Exception as exc:  # noqa: BLE001 —— vault 错误统一成可读失败面
        raise ElevationRefError(
            "资料库地形「{}」取回失败：{}".format(ref.title, exc)) from exc
    try:
        stat = dest.stat()
    except OSError as exc:
        raise ElevationRefError(
            "资料库地形「{}」取回后读不到：{}".format(ref.title, exc)) from exc
    if int(stat.st_size) != int(ref.size):
        try:
            dest.unlink()
        except OSError:
            pass
        raise ElevationRefError(
            "资料库地形「{}」字节数不符（期望 {}，实际 {}）"
            .format(ref.title, ref.size, stat.st_size))
    actual = _md5_file(dest)
    if ref.md5_hex and actual != ref.md5_hex.upper():
        try:
            dest.unlink()
        except OSError:
            pass
        raise ElevationRefError(
            "资料库地形「{}」MD5 与库内 Files.Hash 不一致（库 {}，取回 {}）"
            .format(ref.title, ref.md5_hex.upper(), actual))
    _write_sidecar(dest, ref, actual)
    return dest, True


def prepare_elevation_refs(db: str, selectors: Iterable[str], vault_root: str,
                           cache_dir, env: Optional[dict[str, str]] = None
                           ) -> dict[str, Any]:
    """选择器 → 已校验的本地 tif 路径（只读取回/复用缓存）。

    返回 ``{"paths": [...], "downloaded": [...], "reused": [...],
    "errors": [...], "refs": [...]}``；单项失败不阻断其它条目，由调用方决定
    是否继续（缺高程时零综合预检仍会 fail-closed）。
    """
    refs, errors = resolve_file_refs(db, selectors)
    result: dict[str, Any] = {"paths": [], "downloaded": [], "reused": [],
                              "errors": list(errors), "refs": [r.describe() for r in refs]}
    if not refs:
        return result
    query = str(vault_root or "").strip()
    if not query:
        result["errors"].append("未配置 vault 根，无法取回资料库地形文件")
        return result
    backend = None
    try:
        backend = mvw.build(query, env=env)
        for ref in refs:
            try:
                path, downloaded = ensure_cached(ref, backend, cache_dir)
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(str(exc))
                continue
            result["paths"].append(str(path))
            (result["downloaded"] if downloaded else result["reused"]).append(str(path))
    except Exception as exc:  # noqa: BLE001 —— 连接失败作为整体失败面
        result["errors"].append("vault 连接失败：{}".format(exc))
    finally:
        if backend is not None:
            try:
                backend.close()
            except Exception:  # noqa: BLE001
                pass
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="只读取回资料库地形 tif，供工作簿高程采样（不写库/不挂载）")
    parser.add_argument("--db", required=True, help="目标数据库名（只读）")
    parser.add_argument("--selector", action="append", default=[],
                        help="GeoData Id 或 Title（可多次）")
    parser.add_argument("--vault-root", required=True,
                        help="vault 根（本地目录或 ftp://…）")
    parser.add_argument("--cache-dir", required=True, help="本地缓存目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.selector:
        print("[FAIL] 至少给一个 --selector")
        return 2
    try:
        payload = prepare_elevation_refs(
            args.db, args.selector, args.vault_root, args.cache_dir)
    except ElevationRefError as exc:
        payload = {"paths": [], "downloaded": [], "reused": [],
                   "errors": exc.errors or [str(exc)], "refs": []}
    except Exception as exc:  # noqa: BLE001
        payload = {"paths": [], "downloaded": [], "reused": [],
                   "errors": [str(exc)], "refs": []}
    payload["ok"] = bool(payload["paths"]) and not payload["errors"]
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("[{}] 取回 {} 份（新下载 {}，复用 {}），{} 条错误".format(
            "OK" if payload["ok"] else "FAIL",
            len(payload["paths"]), len(payload["downloaded"]),
            len(payload["reused"]), len(payload["errors"])))
        for path in payload["paths"]:
            print("  " + path)
        for error in payload["errors"]:
            print("  [FAIL] " + error)
    return 0 if payload["paths"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
