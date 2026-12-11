# -*- coding: utf-8 -*-
"""PySide6 商业级「工程 → 站点 → 工况」层级树与算例计算体检面板（只读）。

设计目的：
- 复用 `mup_project_readback.read_project_tree(db)`（工程/站点/工况与孤立工况）
  与 `mup_compute_wait.case_status_snapshot(db, site, case)`（CFD/综合实时完成状态）；
- 展示当前选定工况下挂载的地形/粗糙度/中尺度列表及元素分类统计（风机/测风塔/雷达/网格）；
- 提供一键联动跳转：`单步发送 CFD`、`单步发送综合`、`跳转离线批量导出`。
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable, Optional

import mup_compute_wait as mcw
import mup_project_readback as mpr
import mup_weather_import as mw
import wt_library_cache as wlc
import wt_theme_qt as _qt_theme

logger = logging.getLogger(__name__)

BATCH_POPULATE_SIZE = 200
SEARCH_DEBOUNCE_MS = 250

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QColor, QFont
    from PySide6.QtWidgets import (
        QDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QProgressBar,
        QPushButton,
        QSplitter,
        QTreeWidget,
        QTreeWidgetItem,
        QVBoxLayout,
        QWidget,
    )
    QT_AVAILABLE = True
except Exception:  # noqa: BLE001
    QT_AVAILABLE = False


def fetch_case_health_detail(db: str, site_name: str, case_id: str, case_name: str) -> dict[str, Any]:
    """只读聚合单个工况的：1) CFD/综合计算快照；2) 挂载环境资料；3) 站点元素构成。"""
    cid = str(case_id or "").strip()
    cname = str(case_name or "").strip()
    sname = str(site_name or "").strip()

    compute = {"ok": False, "reason": "未指定站点"}
    if sname:
        try:
            compute = mcw.case_status_snapshot(db, sname, case=(cid or cname or None), query=mw._query_rows)
        except Exception as exc:  # noqa: BLE001
            compute = {"ok": False, "reason": str(exc)}

    env_items: list[dict[str, str]] = []
    elem_counts: dict[str, int] = {}
    if cid:
        try:
            erows = mw._query_rows(
                db,
                "SELECT ISNULL(e.Discriminator,''), ISNULL(ds.Discriminator,''), "
                "ISNULL(f.DisplayName, ISNULL(o.IdOgcData, '')) "
                "FROM dbo.Case_EnvironmentDatas ce "
                "JOIN dbo.EnvironmentData e ON e.Id = ce.EnvironmentDataId "
                "LEFT JOIN dbo.DataSource ds ON ds.EnvironmentData_Id = e.Id "
                "LEFT JOIN dbo.Files f ON f.Id = ds.File_Id "
                "LEFT JOIN dbo.OgcStream o ON o.Id = ds.TopographyStream_Id "
                f"WHERE ce.CaseId = {mw._sql_literal(cid)};",
            ) or []
            for r in erows:
                r = list(r) + [""] * (3 - len(r))
                env_items.append({
                    "env_type": str(r[0]).strip(),
                    "source_type": str(r[1]).strip(),
                    "label": str(r[2]).strip() or "(无文件名)",
                })
        except Exception:  # noqa: BLE001
            pass

        try:
            el_rows = mw._query_rows(
                db,
                "SELECT ISNULL(e.Discriminator,''), COUNT(*) "
                "FROM dbo.Elements e "
                "JOIN dbo.Sites s ON s.Id = e.Parent_Id "
                "JOIN dbo.Cases cs ON cs.Parent_Id = s.Id "
                f"WHERE cs.Id = {mw._sql_literal(cid)} "
                "GROUP BY e.Discriminator;",
            ) or []
            for r in el_rows:
                if len(r) >= 2 and str(r[0]).strip():
                    elem_counts[str(r[0]).strip()] = int(float(r[1]))
        except Exception:  # noqa: BLE001
            pass

    return {
        "case_id": cid,
        "case_name": cname,
        "site_name": sname,
        "compute": compute,
        "environments": env_items,
        "elements": elem_counts,
    }


def _status_badge_text(section: dict[str, Any], label: str) -> tuple[str, str]:
    st = str((section or {}).get("status") or "none")
    n = int((section or {}).get("objects") or 0)
    cnts = (section or {}).get("counts") or {}
    done = int(cnts.get("done") or 0)
    if n == 0 or st == "none":
        return f"{label}: 未创建 (0)", "#64748b"
    if st == "done":
        return f"{label}: 全部完成 ({done}/{n})", "#15803d"
    if st in ("running", "pending"):
        return f"{label}: 计算中/排队 ({done}/{n})", "#1d4ed8"
    if st == "failed":
        return f"{label}: 存在失败 ({done}/{n})", "#b91c1c"
    return f"{label}: {st} ({done}/{n})", "#b45309"


if QT_AVAILABLE:

    class ProjectTreeWidget(QWidget):
        """工程 → 站点 → 工况 三级树览与计算体检工作台。"""

        def __init__(
            self,
            parent: Optional[QWidget] = None,
            *,
            db_getter: Optional[Callable[[], str]] = None,
            on_open_send: Optional[Callable[[str, str], None]] = None,
            on_switch_export: Optional[Callable[[], None]] = None,
            theme: Optional[dict] = None,
        ) -> None:
            super().__init__(parent)
            self.theme = dict(theme or {})
            self._db_getter = db_getter or (lambda: "MUPLocalDb")
            self._on_open_send = on_open_send
            self._on_switch_export = on_switch_export
            self._tree_data: dict[str, Any] = {}
            self._selected_case: Optional[dict[str, str]] = None
            self._loading = False
            self._validating = False
            self._closing = False
            self._tree_generation = 0
            self._detail_seq = 0
            self._pending_detail_tokens: set[int] = set()
            self._stale_refreshed_dbs: set[str] = set()
            self._q: queue.Queue = queue.Queue()
            self._timer = QTimer(self)
            self._timer.timeout.connect(self._drain_queue)
            self._search_timer = QTimer(self)
            self._search_timer.setSingleShot(True)
            self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
            self._search_timer.timeout.connect(self._rebuild_tree)

            self._build_ui()

        def _build_ui(self) -> None:
            root = QVBoxLayout(self)
            root.setContentsMargins(10, 10, 10, 10)
            root.setSpacing(10)

            # 顶部 4 枚工程健康 KPI 卡
            kpi_row = QHBoxLayout()
            kpi_row.setSpacing(10)
            self._kpi_projects = self._make_kpi("📁 工程项目", "0 个", "Projects", "#2563eb")
            self._kpi_sites = self._make_kpi("📍 风场站点", "0 个", "Sites", "#0d9488")
            self._kpi_cases = self._make_kpi("🧭 模拟工况", "0 个", "Cases", "#7c3aed")
            self._kpi_orphans = self._make_kpi("⚠ 孤立工况", "0 个", "无归属站点", "#d97706")
            for k in (self._kpi_projects, self._kpi_sites, self._kpi_cases, self._kpi_orphans):
                kpi_row.addWidget(k["frame"], 1)
            root.addLayout(kpi_row)

            # 检索 + 刷新工具条
            bar = QHBoxLayout()
            bar.setSpacing(8)
            self._search_edit = QLineEdit(self)
            self._search_edit.setPlaceholderText("🔍 按工程名、站点名、工况名或坐标过滤…")
            self._search_edit.textChanged.connect(self._on_search_text_changed)
            bar.addWidget(self._search_edit, 1)

            self._btn_refresh = QPushButton("🔄 读取工程站点树", self)
            self._btn_refresh.setProperty("role", "primary")
            self._btn_refresh.clicked.connect(lambda _=False: self.refresh_tree())
            bar.addWidget(self._btn_refresh)

            self._btn_force_refresh = QPushButton("🩺 强制全量重扫", self)
            self._btn_force_refresh.setToolTip("绕过本地缓存强制重新回读 Projects / Sites / Cases")
            self._btn_force_refresh.clicked.connect(lambda _=False: self.refresh_tree(force_refresh=True))
            bar.addWidget(self._btn_force_refresh)
            root.addLayout(bar)

            # 左右分栏：左树 / 右侧工况健康与快捷发算卡
            split = QSplitter(Qt.Orientation.Horizontal, self)

            self._tree = QTreeWidget(split)
            self._tree.setHeaderLabels(["工程 / 站点 / 工况", "对象范围与说明"])
            self._tree.setColumnWidth(0, 290)
            self._tree.itemSelectionChanged.connect(self._on_selection_changed)
            self._tree.itemExpanded.connect(self._on_item_expanded)
            split.addWidget(self._tree)

            card = QFrame(split)
            card.setProperty("role", "card")
            clay = QVBoxLayout(card)
            clay.setContentsMargins(14, 12, 14, 12)
            clay.setSpacing(10)

            self._detail_title = QLabel("请点击「读取工程站点树」扫描数据库结构", card)
            self._detail_title.setFont(QFont("Microsoft YaHei UI", 10, QFont.Weight.Bold))
            clay.addWidget(self._detail_title)

            self._detail_meta = QLabel("在左侧展开站点并点击任一工况，即可查看环境挂载、元素清单与 CFD/综合完成度。", card)
            self._detail_meta.setWordWrap(True)
            self._detail_meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            clay.addWidget(self._detail_meta)

            # 计算进度状态胶囊行
            stat_row = QHBoxLayout()
            stat_row.setSpacing(10)
            self._cfd_badge = QLabel("CFD: 未检查", card)
            self._cfd_badge.setStyleSheet("padding: 6px 10px; border-radius: 6px; background: #f1f5f9; font-weight: 600;")
            self._wra_badge = QLabel("综合: 未检查", card)
            self._wra_badge.setStyleSheet("padding: 6px 10px; border-radius: 6px; background: #f1f5f9; font-weight: 600;")
            stat_row.addWidget(self._cfd_badge, 1)
            stat_row.addWidget(self._wra_badge, 1)
            clay.addLayout(stat_row)

            # 环境资料与元素配置列表
            lbl_env = QLabel("🗺️ 挂载地理环境与站点元素摘要：", card)
            lbl_env.setProperty("role", "fieldLabel")
            clay.addWidget(lbl_env)
            self._detail_list = QListWidget(card)
            clay.addWidget(self._detail_list, 1)

            # 快捷后续操作栏
            act_row = QHBoxLayout()
            act_row.setSpacing(8)
            self._btn_send_cfd = QPushButton("🚀 单步发送 CFD…", card)
            self._btn_send_cfd.setEnabled(False)
            self._btn_send_cfd.clicked.connect(lambda: self._trigger_send("cfd"))
            act_row.addWidget(self._btn_send_cfd)

            self._btn_send_wra = QPushButton("🚀 单步发送综合…", card)
            self._btn_send_wra.setEnabled(False)
            self._btn_send_wra.clicked.connect(lambda: self._trigger_send("wra"))
            act_row.addWidget(self._btn_send_wra)

            self._btn_go_export = QPushButton("📤 离线批量导出", card)
            self._btn_go_export.clicked.connect(self._trigger_export)
            act_row.addWidget(self._btn_go_export)
            clay.addLayout(act_row)

            split.addWidget(card)
            split.setStretchFactor(0, 5)
            split.setStretchFactor(1, 5)
            root.addWidget(split, 1)

            # 读取数据库时的不确定进度条：回读 Projects/Sites/Cases 的耗时取决于
            # 库规模与网络，用忙碌条 + 底部阶段文案表明「正在读文件」。
            self._progress = QProgressBar(self)
            self._progress.setRange(0, 0)
            self._progress.setTextVisible(False)
            self._progress.setFixedHeight(6)
            self._progress.setVisible(False)
            root.addWidget(self._progress)

            self._status_lbl = QLabel("就绪：等待读取工程站点树。", self)
            self._status_lbl.setProperty("role", "muted")
            root.addWidget(self._status_lbl)

        def _make_kpi(self, title: str, val: str, sub: str, accent: str) -> dict[str, Any]:
            card = QFrame(self)
            card.setProperty("role", "card")
            card.setStyleSheet(f"QFrame[role='card'] {{ border-left: 4px solid {accent}; }}")
            lay = QVBoxLayout(card)
            lay.setContentsMargins(12, 8, 12, 8)
            lay.setSpacing(2)
            t = QLabel(title, card)
            t.setProperty("role", "muted")
            v = QLabel(val, card)
            v.setFont(QFont("Microsoft YaHei UI", 13, QFont.Weight.Bold))
            s = QLabel(sub, card)
            s.setProperty("role", "muted")
            lay.addWidget(t)
            lay.addWidget(v)
            lay.addWidget(s)
            return {"frame": card, "value": v, "sub": s}

        def _sync_progress_visible(self) -> None:
            """按后台读取状态显示/隐藏忙碌进度条。"""
            busy = bool(self._loading or self._validating)
            try:
                self._progress.setVisible(busy and not self._closing)
            except Exception:  # noqa: BLE001 —— 展示面异常不影响读取
                pass

        def _stop_timer_if_idle(self) -> None:
            if (
                not self._loading
                and not self._validating
                and not self._pending_detail_tokens
                and self._q.empty()
                and self._timer.isActive()
            ):
                self._timer.stop()
            self._sync_progress_visible()

        def _stop_background_tasks(self) -> None:
            self._closing = True
            self._loading = False
            self._validating = False
            self._tree_generation += 1
            self._detail_seq += 1
            self._pending_detail_tokens.clear()
            for t in (self._timer, self._search_timer):
                try:
                    if t.isActive():
                        t.stop()
                except Exception:  # noqa: BLE001
                    pass
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._sync_progress_visible()

        def closeEvent(self, event) -> None:
            self._stop_background_tasks()
            super().closeEvent(event)

        def _on_search_text_changed(self, _text: str = "") -> None:
            try:
                if self._closing:
                    return
                self._search_timer.start(SEARCH_DEBOUNCE_MS)
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._on_search_text_changed failed")
                self._status_lbl.setText(f"搜索防抖异常: {exc}")

        def apply_loaded_tree(
            self,
            data: dict[str, Any],
            db_name: str = "",
            *,
            from_cache: bool = False,
            status_suffix: str = "",
        ) -> None:
            self._tree_data = dict(data or {})
            projects = self._tree_data.get("projects") or []
            sites = self._tree_data.get("sites") or []
            orphans = self._tree_data.get("orphan_cases") or []
            n_cases = sum(len(s.get("cases") or []) for s in sites) + len(orphans)

            self._kpi_projects["value"].setText(f"{len(projects)} 个")
            self._kpi_sites["value"].setText(f"{len(sites)} 个")
            self._kpi_cases["value"].setText(f"{n_cases} 个")
            self._kpi_orphans["value"].setText(f"{len(orphans)} 个")
            cache_note = status_suffix or ("（本地缓存命中）" if from_cache else "")
            self._status_lbl.setText(
                f"已加载 {db_name or '目标库'}：{len(projects)} 工程 · {len(sites)} 站点 · {n_cases} 工况{cache_note}"
            )
            self._rebuild_tree()

        def refresh_tree(self, *, force_refresh: bool = False) -> None:
            db = str(self._db_getter() or "").strip()
            if self._closing or not db or self._loading:
                return
            if not force_refresh:
                cached = None
                try:
                    cached = wlc.load_project_tree_cache_any(db)
                except Exception:  # noqa: BLE001
                    cached = None
                if cached is not None and isinstance(cached.get("tree"), dict):
                    self.apply_loaded_tree(
                        cached["tree"],
                        db,
                        from_cache=True,
                        status_suffix="（本地缓存，正在后台校验最新…）",
                    )
                    if not self._validating:
                        self._validating = True
                        self._sync_progress_visible()

                        def _revalidate_worker() -> None:
                            try:
                                fp = wlc.probe_project_tree_fingerprint(db)
                                if fp is not None and fp == cached.get("tables"):
                                    ok_msg = (
                                        "本地缓存·TTL 内复用指纹"
                                        if wlc.last_fingerprint_was_ttl()
                                        else "本地缓存·已校验最新"
                                    )
                                    self._q.put(("validated", (db, True, ok_msg)))
                                    return
                                if fp is None:
                                    self._q.put(("validated", (db, False, "校验超时或不可达，当前展示本地缓存（点刷新重试）")))
                                    return
                                if db not in self._stale_refreshed_dbs:
                                    self._stale_refreshed_dbs.add(db)
                                    res, from_cache = wlc.read_project_tree_cached(db, force_refresh=True)
                                    if res.ok or (res.data or {}).get("sites"):
                                        self._q.put(("tree", (res.data or {}, db, from_cache)))
                                    else:
                                        self._q.put(("error", res.message))
                                else:
                                    self._q.put(("validated", (db, False, "本地缓存已过期，请点击刷新获取最新")))
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("validated", (db, False, f"校验异常，展示本地缓存（{exc}）")))

                        threading.Thread(target=_revalidate_worker, daemon=True).start()
                        if not self._timer.isActive():
                            self._timer.start(50)
                    return

            self._loading = True
            self._sync_progress_visible()
            self._btn_refresh.setEnabled(False)
            self._btn_force_refresh.setEnabled(False)
            self._status_lbl.setText(f"正在回读 {db} 工程站点结构…")

            def _worker() -> None:
                try:
                    res, from_cache = wlc.read_project_tree_cached(db, force_refresh=force_refresh)
                    if res.ok or (res.data or {}).get("sites"):
                        self._q.put(("tree", (res.data or {}, db, from_cache)))
                    else:
                        self._q.put(("error", res.message))
                except Exception as exc:  # noqa: BLE001
                    self._q.put(("error", str(exc)))

            threading.Thread(target=_worker, daemon=True).start()
            if not self._timer.isActive():
                self._timer.start(50)

        def _drain_queue(self) -> None:
            try:
                if self._closing:
                    while True:
                        try:
                            self._q.get_nowait()
                        except queue.Empty:
                            break
                    self._stop_timer_if_idle()
                    return
                while True:
                    try:
                        kind, payload = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "tree":
                        self._loading = False
                        self._validating = False
                        self._btn_refresh.setEnabled(True)
                        self._btn_force_refresh.setEnabled(True)
                        if len(payload) == 3:
                            data, db, from_cache = payload
                        else:
                            data, db = payload
                            from_cache = False
                        self.apply_loaded_tree(data, db, from_cache=from_cache)
                    elif kind == "validated":
                        self._validating = False
                        db_v, ok_v, note_v = payload
                        cur_db = str(self._db_getter() or "").strip()
                        if not cur_db or cur_db == db_v:
                            projects = self._tree_data.get("projects") or []
                            sites = self._tree_data.get("sites") or []
                            orphans = self._tree_data.get("orphan_cases") or []
                            n_cases = sum(len(s.get("cases") or []) for s in sites) + len(orphans)
                            tag = note_v or ("本地缓存·已校验最新" if ok_v else "")
                            self._status_lbl.setText(
                                f"已加载 {db_v or '目标库'}：{len(projects)} 工程 · {len(sites)} 站点 · {n_cases} 工况（{tag}）"
                            )
                    elif kind == "detail":
                        token, detail = payload
                        self._pending_detail_tokens.discard(token)
                        if token == self._detail_seq and not self._closing:
                            self._apply_case_health(detail)
                    elif kind == "detail_err":
                        token, err = payload
                        self._pending_detail_tokens.discard(token)
                        if token == self._detail_seq and not self._closing:
                            self._cfd_badge.setText("CFD: 查询失败")
                            self._wra_badge.setText("综合: —")
                            self._detail_list.clear()
                            self._detail_list.addItem(f"体检失败: {err}")
                    elif kind == "error":
                        self._loading = False
                        self._validating = False
                        self._btn_refresh.setEnabled(True)
                        self._btn_force_refresh.setEnabled(True)
                        self._status_lbl.setText(f"读取工程树失败: {payload}")
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._drain_queue failed")
                self._loading = False
                self._validating = False
                self._btn_refresh.setEnabled(True)
                self._btn_force_refresh.setEnabled(True)
                self._status_lbl.setText(f"处理后台结果失败: {exc}")
            finally:
                self._stop_timer_if_idle()

        def _make_case_item(self, site: dict[str, Any], c: dict[str, Any]) -> QTreeWidgetItem:
            cname = str(c.get("name") or c.get("id") or "")
            crad = c.get("radius")
            crad_txt = f"R={crad:g}m" if isinstance(crad, (int, float)) else ""
            ci = QTreeWidgetItem([f"🧭 {cname}", f"EPSG/中心 {c.get('center_x')},{c.get('center_y')} {crad_txt}"])
            ci.setData(0, Qt.ItemDataRole.UserRole, {"kind": "case", "site": site, "obj": c})
            return ci

        def _populate_case_batch(
            self,
            parent_item: QTreeWidgetItem,
            site_obj: dict[str, Any],
            cases: list[dict[str, Any]],
            gen: int,
            start_idx: int = 0,
        ) -> None:
            try:
                if self._closing or gen != self._tree_generation:
                    return
                end_idx = min(len(cases), start_idx + BATCH_POPULATE_SIZE)
                self._tree.setUpdatesEnabled(False)
                try:
                    for c in cases[start_idx:end_idx]:
                        parent_item.addChild(self._make_case_item(site_obj, c))
                finally:
                    self._tree.setUpdatesEnabled(True)
                if end_idx < len(cases):
                    QTimer.singleShot(
                        0,
                        lambda it=parent_item, s=site_obj, cs=cases, g=gen, nxt=end_idx:
                            self._populate_case_batch(it, s, cs, g, nxt),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._populate_case_batch failed")
                self._status_lbl.setText(f"加载子节点失败: {exc}")

        def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
            try:
                if self._closing or item is None:
                    return
                meta = item.data(0, Qt.ItemDataRole.UserRole)
                if not isinstance(meta, dict) or meta.get("kind") != "site":
                    return
                if meta.get("cases_loaded"):
                    return
                site_obj = meta.get("obj") or {}
                cases = site_obj.get("cases") or []
                updated_meta = dict(meta)
                updated_meta["cases_loaded"] = True
                item.setData(0, Qt.ItemDataRole.UserRole, updated_meta)
                if cases:
                    self._populate_case_batch(item, site_obj, cases, self._tree_generation, 0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._on_item_expanded failed")
                self._status_lbl.setText(f"展开站点失败: {exc}")

        def _rebuild_tree(self) -> None:
            try:
                if self._closing:
                    return
                self._tree_generation += 1
                gen = self._tree_generation
                self._tree.setUpdatesEnabled(False)
                try:
                    self._tree.clear()
                    needle = self._search_edit.text().strip().casefold()
                    projects = self._tree_data.get("projects") or []
                    sites = self._tree_data.get("sites") or []
                    orphans = self._tree_data.get("orphan_cases") or []

                    if projects:
                        p_root = QTreeWidgetItem(["📁 工程项目清单", f"{len(projects)} 项"])
                        for p in projects:
                            pname = str(p.get("name") or p.get("id") or "")
                            if needle and needle not in pname.casefold():
                                continue
                            it = QTreeWidgetItem([f"📋 {pname}", str(p.get("description") or "")])
                            it.setData(0, Qt.ItemDataRole.UserRole, {"kind": "project", "obj": p})
                            p_root.addChild(it)
                        if p_root.childCount() > 0 or not needle:
                            self._tree.addTopLevelItem(p_root)
                            p_root.setExpanded(True)

                    s_root = QTreeWidgetItem(["📍 站点与模拟工况树", f"{len(sites)} 站点"])
                    for s in sites:
                        sname = str(s.get("name") or s.get("id") or "")
                        cases = s.get("cases") or []
                        rad = s.get("radius")
                        rad_txt = f"R={rad:g}m" if isinstance(rad, (int, float)) else ""
                        if not needle:
                            si = QTreeWidgetItem([f"🏔 {sname}", f"{len(cases)} 工况 {rad_txt}"])
                            si.setData(0, Qt.ItemDataRole.UserRole, {"kind": "site", "obj": s, "cases_loaded": False})
                            if cases:
                                si.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
                            else:
                                si.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicatorWhenChildless)
                            s_root.addChild(si)
                        else:
                            s_hit = needle in sname.casefold()
                            matched_cases = [
                                c for c in cases
                                if s_hit or needle in str(c.get("name") or c.get("id") or "").casefold()
                            ]
                            if s_hit or matched_cases:
                                si = QTreeWidgetItem([f"🏔 {sname}", f"{len(cases)} 工况 {rad_txt}"])
                                si.setData(0, Qt.ItemDataRole.UserRole, {"kind": "site", "obj": s, "cases_loaded": True})
                                s_root.addChild(si)
                                if matched_cases:
                                    self._populate_case_batch(si, s, matched_cases, gen, 0)
                                si.setExpanded(True)
                    if s_root.childCount() > 0 or not needle:
                        self._tree.addTopLevelItem(s_root)
                        s_root.setExpanded(True)

                    if orphans and not needle:
                        o_root = QTreeWidgetItem(["⚠ 孤立工况 (无有效 Site)", f"{len(orphans)} 个"])
                        for c in orphans[:BATCH_POPULATE_SIZE]:
                            ci = QTreeWidgetItem([f"🧭 {c.get('name') or c.get('id')}", str(c.get("id") or "")])
                            ci.setData(0, Qt.ItemDataRole.UserRole, {"kind": "case", "site": {}, "obj": c})
                            o_root.addChild(ci)
                        self._tree.addTopLevelItem(o_root)
                        if len(orphans) > BATCH_POPULATE_SIZE:
                            self._populate_case_batch(o_root, {}, orphans, gen, BATCH_POPULATE_SIZE)
                finally:
                    self._tree.setUpdatesEnabled(True)
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._rebuild_tree failed")
                self._status_lbl.setText(f"构建工程树失败: {exc}")

        def _on_selection_changed(self) -> None:
            try:
                if self._closing:
                    return
                items = self._tree.selectedItems()
                if not items:
                    return
                meta = items[0].data(0, Qt.ItemDataRole.UserRole)
                if not isinstance(meta, dict):
                    return
                kind = meta.get("kind")
                obj = meta.get("obj") or {}
                self._detail_list.clear()

                if kind == "project":
                    self._detail_seq += 1
                    self._selected_case = None
                    self._btn_send_cfd.setEnabled(False)
                    self._btn_send_wra.setEnabled(False)
                    self._detail_title.setText(f"📋 工程：{obj.get('name')}")
                    self._detail_meta.setText(
                        f"<b>ID:</b> {obj.get('id')}<br>"
                        f"<b>经纬度:</b> {obj.get('latitude') or '—'}, {obj.get('longitude') or '—'}<br>"
                        f"<b>说明:</b> {obj.get('description') or '（无）'}"
                    )
                    return

                if kind == "site":
                    self._detail_seq += 1
                    self._selected_case = None
                    self._btn_send_cfd.setEnabled(False)
                    self._btn_send_wra.setEnabled(False)
                    self._detail_title.setText(f"🏔 站点：{obj.get('name')}")
                    self._detail_meta.setText(
                        f"<b>ID:</b> {obj.get('id')}<br>"
                        f"<b>中心/半径:</b> ({obj.get('center_x')}, {obj.get('center_y')}) / R={obj.get('radius')} m<br>"
                        f"<b>投影:</b> {obj.get('projection') or '—'} &nbsp;|&nbsp; <b>归属:</b> {obj.get('owner_id') or '—'}"
                    )
                    return

                if kind == "case":
                    site = meta.get("site") or {}
                    sname = str(site.get("name") or "")
                    cname = str(obj.get("name") or "")
                    cid = str(obj.get("id") or "")
                    self._detail_seq += 1
                    token = self._detail_seq
                    self._selected_case = {"site_name": sname, "case_id": cid, "case_name": cname}
                    self._btn_send_cfd.setEnabled(True)
                    self._btn_send_wra.setEnabled(True)
                    self._detail_title.setText(f"🧭 工况：{sname} / {cname}")
                    self._detail_meta.setText(
                        f"<b>Case Id:</b> {cid}<br>"
                        f"<b>中心/半径:</b> ({obj.get('center_x')}, {obj.get('center_y')}) / R={obj.get('radius')} m<br>"
                        "正在异步读取计算完成状态与挂载资料…"
                    )
                    self._cfd_badge.setText("CFD: 读取中…")
                    self._cfd_badge.setStyleSheet("padding: 6px 10px; border-radius: 6px; background: #f1f5f9; font-weight: 600;")
                    self._wra_badge.setText("综合: 读取中…")
                    self._wra_badge.setStyleSheet("padding: 6px 10px; border-radius: 6px; background: #f1f5f9; font-weight: 600;")
                    self._detail_list.addItem("正在读取挂载环境与元素统计…")

                    db = str(self._db_getter() or "").strip()
                    if db and cid:
                        self._pending_detail_tokens.add(token)

                        def _detail_worker() -> None:
                            try:
                                detail = fetch_case_health_detail(db, sname, cid, cname)
                                self._q.put(("detail", (token, detail)))
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("detail_err", (token, str(exc))))

                        threading.Thread(target=_detail_worker, daemon=True).start()
                        if not self._timer.isActive():
                            self._timer.start(50)
            except Exception as exc:  # noqa: BLE001
                logger.exception("ProjectTreeWidget._on_selection_changed failed")
                self._status_lbl.setText(f"选择节点处理异常: {exc}")

        def _apply_case_health(self, detail: dict[str, Any]) -> None:
            comp = detail.get("compute") or {}
            if comp.get("ok"):
                cfd_txt, cfd_c = _status_badge_text(comp.get("cfd") or {}, "CFD")
                wra_txt, wra_c = _status_badge_text(comp.get("synthesis") or {}, "综合")
                self._cfd_badge.setText(cfd_txt)
                self._cfd_badge.setStyleSheet(
                    f"padding: 6px 10px; border-radius: 6px; background: #f1f5f9; color: {cfd_c}; font-weight: 700;"
                )
                self._wra_badge.setText(wra_txt)
                self._wra_badge.setStyleSheet(
                    f"padding: 6px 10px; border-radius: 6px; background: #f1f5f9; color: {wra_c}; font-weight: 700;"
                )
            else:
                reason = comp.get("reason") or "不可用"
                self._cfd_badge.setText(f"CFD: {reason}")
                self._wra_badge.setText("综合: —")

            self._detail_list.clear()
            envs = detail.get("environments") or []
            if envs:
                for e in envs:
                    li = QListWidgetItem(f"🗺️ [环境] {e['env_type']} · {e['label']}")
                    li.setForeground(QColor("#1d4ed8"))
                    self._detail_list.addItem(li)
            else:
                self._detail_list.addItem("⚠ 该工况尚未挂载地形/粗糙度等环境数据")

            elems = detail.get("elements") or {}
            if elems:
                for disc, cnt in sorted(elems.items()):
                    self._detail_list.addItem(f"🧩 [元素] {disc}: {cnt} 个")
            else:
                self._detail_list.addItem("🧩 站点下暂无元素记录")

            self._detail_meta.setText(
                f"<b>Case Id:</b> {detail.get('case_id')}<br>"
                f"<b>站点 / 工况:</b> {detail.get('site_name')} / {detail.get('case_name')}"
            )

        def _trigger_send(self, kind: str) -> None:
            if self._on_open_send and self._selected_case:
                target = self._selected_case.get("case_name") or self._selected_case.get("site_name") or ""
                self._on_open_send(kind, target)

        def _trigger_export(self) -> None:
            if self._on_switch_export:
                self._on_switch_export()

    class ProjectTreeDialogQt(QDialog):
        """独立的工程站点树与算例计算体检专用窗口。"""

        def __init__(
            self,
            parent: Any = None,
            *,
            default_db: str = "",
            db_candidates: Optional[list[str]] = None,
            default_vault: str = "",
            work_dir: str = "",
            project_params: Optional[dict[str, Any]] = None,
            prod_checker: Optional[Callable[[str], bool]] = None,
            prod_confirmer: Optional[Callable[[str], bool]] = None,
            auto_refresh: bool = False,
            show_notes: bool = True,
            theme: Optional[dict] = None,
        ) -> None:
            _qt_theme.ensure_qapplication()
            super().__init__(_qt_theme.qt_parent_or_none(parent))
            self._target_db = str(default_db or "").strip()
            self._default_vault = str(default_vault or "").strip()
            # 全局「显示详细说明」开关：关闭时隐藏顶部库/Vault 上下文与解释小字。
            self._show_notes = bool(show_notes)
            self._work_dir = str(work_dir or "").strip()
            self._project_params = dict(project_params or {})
            self._prod_checker = prod_checker
            self._prod_confirmer = prod_confirmer
            self.theme = dict(theme or {})

            self.setWindowTitle("🏗️ MUP 工程站点树与计算状态体检")
            self.resize(1080, 700)
            self.setMinimumSize(900, 560)
            self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(self.theme))

            root = QVBoxLayout(self)
            root.setContentsMargins(16, 14, 16, 14)
            root.setSpacing(10)

            card = QFrame(self)
            card.setProperty("role", "card")
            # 这张卡只有「目标库 / Vault」与一句解释；关闭详细说明时整卡不占位。
            card.setVisible(self._show_notes)
            clay = QHBoxLayout(card)
            clay.setContentsMargins(14, 10, 14, 10)
            clay.setSpacing(10)

            vault_disp = self._default_vault or "（未设置）"
            self._context_lbl = QLabel(
                f"目标库：{self._target_db or '（未设置）'}　Vault：{vault_disp}",
                card,
            )
            self._context_lbl.setProperty("role", "fieldLabel")
            self._context_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            clay.addWidget(self._context_lbl)

            hint = QLabel(
                "（沿用「分步与批量」顶部设置）只读结构体检：查看工程/站点/工况与 CFD/综合完成度。",
                card,
            )
            hint.setProperty("role", "muted")
            hint.setWordWrap(True)
            clay.addWidget(hint, 1)
            root.addWidget(card)

            self.project_tree = ProjectTreeWidget(
                self,
                db_getter=lambda: self._target_db,
                on_open_send=self._on_open_send,
                on_switch_export=self._on_open_export,
                theme=self.theme,
            )
            root.addWidget(self.project_tree, 1)

            foot = QHBoxLayout()
            foot.addStretch(1)
            btn_close = QPushButton("关闭", self)
            btn_close.clicked.connect(self.accept)
            foot.addWidget(btn_close)
            root.addLayout(foot)

            if auto_refresh and self._target_db:
                self.project_tree.refresh_tree()

        def done(self, result: int) -> None:
            try:
                self.project_tree._stop_background_tasks()
            except Exception:  # noqa: BLE001
                pass
            super().done(result)

        def closeEvent(self, event) -> None:
            try:
                self.project_tree._stop_background_tasks()
            except Exception:  # noqa: BLE001
                pass
            super().closeEvent(event)

        def _on_open_send(self, kind: str, case_token: str) -> None:
            import wt_batch_import_qt as _bqt
            cands = [self._target_db] if self._target_db else []
            _bqt.open_send_compute_qt(
                self,
                kind=kind,
                default_db=self._target_db,
                db_candidates=cands,
                default_site=case_token,
                prod_checker=self._prod_checker,
                prod_confirmer=self._prod_confirmer,
                theme=self.theme,
            )

        def _on_open_export(self) -> None:
            import wt_batch_import_qt as _bqt
            _bqt.open_batch_tools_workbench_qt(
                self,
                initial_tab=_bqt.BatchToolsWorkbenchQt.TAB_EXPORT,
                default_db=self._target_db,
                default_vault=self._default_vault,
                work_dir=self._work_dir,
                project_params=self._project_params,
                prod_checker=self._prod_checker,
                prod_confirmer=self._prod_confirmer,
                theme=self.theme,
            )


def open_project_tree_qt(parent: Any = None, **kwargs: Any) -> Optional[bool]:
    """独立打开工程站点树与计算体检窗口（模态）。"""
    if not QT_AVAILABLE:
        raise RuntimeError("PySide6 不可用")
    kwargs.setdefault("auto_refresh", True)
    dlg = ProjectTreeDialogQt(parent, **kwargs)
    return dlg.exec() == QDialog.DialogCode.Accepted
