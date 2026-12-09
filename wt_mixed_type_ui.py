# encoding: utf-8
"""逐元素机型/版本混排编辑控件（P1-4，「项目参数预览 → 混排机型/版本」页签）。

判定/计数全部委托 wt_wizard_defaults.mixed_type_plan（与启动门禁同一实现）；
本控件只负责筛选、勾选、批量赋值与展示。保存时只落「显式覆盖」：

    {"elementTypeMode": "mixed",
     "elementTypes": {"JWD1": "WT6250D220_A.4", ...},
     "elementVersions": {"JWD1": "华润Ⅰ类-0.429", ...},
     "mappingTypes": {"Mapping(1)": "WT5000D220", ...},
     "mappingVersions": {"Mapping(1)": "某版本", ...}}

未显式设置的风机元素由工作簿生成器按全局机型补齐（写者要求 --element-type
覆盖该综合全部风机元素）；elementVersions 可只给一部分元素，其余回退到
synthesisWtTypeVersion。克隆行（Wohler m=4/10）继承首种子，不接受单独版本。

绘图元素（drawing_elements，通常只有 Mapping(1)）对应 MUP 自定义风场里的
「应用于绘图的风机类型」：必须与「风机对应的风机类型」一致（2026-12-01 用户
口径）。解析顺序：显式 mappingTypes → 全部风机元素恰 1 个机型时自动挂 →
混排时用绘图默认机型（synthesisDrawingType，人工默认）→ 无法确定即未指定；
"""
import tkinter as tk
from tkinter import ttk

import wt_dpi
import wt_theme
import wt_wizard_defaults as wwd

# 筛选输入的去抖窗口（与专家模式步骤列表同一节奏，150ms 足够覆盖连续按键）。
FILTER_DEBOUNCE_MS = 150

STATUS_FILTER_ALL = "全部元素"
STATUS_FILTER_PROBLEMS = "仅看未覆盖/冲突"
STATUS_FILTER_READY = "仅看无问题"
STATUS_FILTER_CHOICES = (STATUS_FILTER_ALL, STATUS_FILTER_PROBLEMS,
                         STATUS_FILTER_READY)


def library_index(entries) -> dict:
    """机型库扫描结果 → {机型: {"versions": set, "usable": set}}。

    只有版本行、没有曲线行的伪版本在 MUP 里选不出曲线（见 mup_turbine_library
    的可用性口径），这里如实分成两个集合：版本名用于「属于机型」校验，usable
    用于「能算出曲线」校验。
    """
    index = {}
    for entry in entries or []:
        name = str(getattr(entry, "name", "") or "").strip()
        if not name:
            continue
        versions, usable = set(), set()
        for version in getattr(entry, "versions", ()) or ():
            version_name = str(getattr(version, "name", "") or "").strip()
            if not version_name:
                continue
            versions.add(version_name)
            if bool(getattr(version, "has_curves", False)):
                usable.add(version_name)
        index[name] = {"versions": versions, "usable": usable}
    return index


class MixedTypeSelector(tk.Frame):
    """元素表 + 批量设置 + 校验状态。

    `global_type_getter`/`global_version_getter` 读预览⑤ 的机型/Cp 输入框与已保存
    的综合机型版本：未显式设置的元素显示「继承全局」，保存时不展开进映射表。
    `library_mode_getter` 为 True 时按目标库扫描结果校验（库内直接选用与 .wtg
    解析是互斥来源）；机型库没扫描（`library_index_getter() is None`）只打
    「未校验」，不把未知当冲突。
    """

    def __init__(self, parent, elements, params, project_index=None, theme=None,
                 global_type_getter=None, global_version_getter=None,
                 library_mode_getter=None, library_index_getter=None,
                 drawing_elements=None, drawing_default_type_getter=None,
                 show_notes: bool = True):
        theme = theme or wt_theme.get_palette()
        super().__init__(parent, bg=theme["bg"])
        self.theme = theme
        self.show_notes = bool(show_notes)
        self.elements = []
        for name in elements or []:
            text = str(name or "").strip()
            if text and text not in self.elements:
                self.elements.append(text)
        self.drawing_elements = drawing_elements
        mode, types_map, versions_map = wwd.mixed_type_params(params)
        drawing_types_map, drawing_versions_map = wwd.mapping_type_params(params)
        self.mode_var = tk.StringVar(value=mode)
        self.element_types = dict(types_map)
        self.element_versions = dict(versions_map)
        self.mapping_types = dict(drawing_types_map)
        self.mapping_versions = dict(drawing_versions_map)
        self.checked = set()
        self.project_index = project_index if isinstance(project_index, dict) else {}
        self._global_type_getter = global_type_getter or (lambda: "")
        self._global_version_getter = global_version_getter or (lambda: "")
        self._library_mode_getter = library_mode_getter or (lambda: False)
        self._library_index_getter = library_index_getter or (lambda: None)
        self._drawing_default_type_getter = (
            drawing_default_type_getter or (lambda: ""))
        self.filter_var = tk.StringVar()
        self.status_var = tk.StringVar()
        self.summary_var = tk.StringVar()
        self.stale_var = tk.StringVar()
        self.batch_type_var = tk.StringVar()
        self.batch_version_var = tk.StringVar()
        self._render_after_id = None
        self._last_plan = None
        self._build()
        self.filter_var.trace_add("write", lambda *_args: self.schedule_refresh())
        self.refresh()

    # ── 对外状态 ────────────────────────────────────────────────────────
    def _drawing_element_names(self):
        source = self.drawing_elements
        if callable(source):
            try:
                source = source()
            except Exception:  # noqa: BLE001 —— 取不到就按无绘图元素处理
                source = ()
        names = []
        for name in source or ():
            text = str(name or "").strip()
            if text and text not in names and text not in self.elements:
                names.append(text)
        return names

    def set_mode(self, mode) -> None:
        if mode not in (wwd.MIXED_TYPE_MODE_GLOBAL, wwd.MIXED_TYPE_MODE_MIXED):
            raise ValueError("未知机型来源模式：{!r}".format(mode))
        self.mode_var.set(mode)
        self._on_mode_change()

    def plan(self) -> dict:
        """按当前界面状态重算（与启动门禁同一实现）。"""
        return wwd.mixed_type_plan(
            self.elements, self._params_snapshot(),
            project_index=self.project_index,
            library_index=self._library_index_getter(),
            global_type=str(self._global_type_getter() or ""),
            global_version=str(self._global_version_getter() or ""),
            library_mode=bool(self._library_mode_getter()),
            drawing_elements=self._drawing_element_names(),
            drawing_default_type=str(self._drawing_default_type_getter() or ""))

    def current_plan(self):
        return self._last_plan

    def result(self):
        """保存值：统一机型返回 None（调用方删除五个键）；混排返回显式覆盖。"""
        if self.mode_var.get() != wwd.MIXED_TYPE_MODE_MIXED:
            return None
        values = {
            wwd.MIXED_TYPE_MODE_KEY: wwd.MIXED_TYPE_MODE_MIXED,
            wwd.MIXED_TYPE_PARAM_TYPES: dict(sorted(self.element_types.items())),
            wwd.MIXED_TYPE_PARAM_VERSIONS: dict(sorted(self.element_versions.items())),
        }
        # 绘图元素映射只在真有显式值时落盘；空映射由保存逻辑删除旧键。
        if self.mapping_types:
            values[wwd.MIXED_TYPE_PARAM_MAPPING_TYPES] = dict(
                sorted(self.mapping_types.items()))
        if self.mapping_versions:
            values[wwd.MIXED_TYPE_PARAM_MAPPING_VERSIONS] = dict(
                sorted(self.mapping_versions.items()))
        return values

    # ── 布局 ────────────────────────────────────────────────────────────
    def _build(self) -> None:
        theme = self.theme
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)
        if self.show_notes:
            tk.Label(
                self,
                text=("写者契约：--element-type 必须覆盖本综合全部风机元素；"
                      "--element-version 可只给部分元素（其余继承「综合机型版本」，"
                      "留空则自动取 TOP1 曲线）。「绘图（应用于绘图）」行对应 MUP 自定义"
                      "风场里「应用于绘图的风机类型」，与「风机对应的风机类型」分开设置；"
                      "未显式选择时按绘图默认机型或唯一机型自动挂。保存只记录显式覆盖；"
                      "克隆行（Wohler m=4/10）继承首种子，不能单独指定版本。"),
                bg=theme["bg"], fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                anchor="w", justify="left", wraplength=wt_dpi.scale(880),
            ).grid(row=0, column=0, sticky="w", padx=10, pady=(10, 4))

        mode_row = tk.Frame(self, bg=theme["bg"])
        mode_row.grid(row=1, column=0, sticky="w", padx=10)
        tk.Label(mode_row, text="机型来源", bg=theme["bg"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        for text, mode in (("全场统一机型", wwd.MIXED_TYPE_MODE_GLOBAL),
                           ("逐元素混排（高级）", wwd.MIXED_TYPE_MODE_MIXED)):
            tk.Radiobutton(
                mode_row, text=text, variable=self.mode_var, value=mode,
                command=self._on_mode_change, bg=theme["bg"], fg=theme["text"],
                activebackground=theme["bg"], activeforeground=theme["text"],
                selectcolor=theme["card"], highlightthickness=0,
                font=("Microsoft YaHei UI", 9),
            ).pack(side=tk.LEFT, padx=(10, 4))
        tk.Label(mode_row, textvariable=self.summary_var, bg=theme["bg"],
                 fg=theme["text"], font=("Microsoft YaHei UI", 9, "bold"),
                 anchor="w").pack(side=tk.LEFT, padx=(16, 0), fill=tk.X,
                                  expand=True)

        filter_row = tk.Frame(self, bg=theme["bg"])
        filter_row.grid(row=2, column=0, sticky="ew", padx=10, pady=(8, 2))
        tk.Label(filter_row, text="筛选", bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        tk.Entry(filter_row, textvariable=self.filter_var, width=18,
                 font=("Microsoft YaHei UI", 9), relief=tk.FLAT,
                 highlightthickness=1,
                 highlightbackground=theme["border"]).pack(side=tk.LEFT,
                                                             padx=(6, 6), ipady=2)
        self.status_filter = ttk.Combobox(
            filter_row, state="readonly", width=20, values=STATUS_FILTER_CHOICES,
            font=("Microsoft YaHei UI", 9))
        self.status_filter.current(0)
        self.status_filter.bind(
            "<<ComboboxSelected>>", lambda _event: self.schedule_refresh())
        self.status_filter.pack(side=tk.LEFT)
        tk.Button(filter_row, text="全选当前筛选", command=self.select_visible,
                  bg=theme["card"], fg=theme["text"], relief=tk.FLAT, padx=10,
                  pady=2, cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(
            side=tk.LEFT, padx=(8, 4))
        tk.Button(filter_row, text="清空勾选", command=self.clear_checked,
                  bg=theme["card"], fg=theme["text"], relief=tk.FLAT, padx=10,
                  pady=2, cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(side=tk.LEFT)

        batch_row = tk.Frame(self, bg=theme["bg"])
        batch_row.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 2))
        tk.Label(batch_row, text="批量设置", bg=theme["bg"], fg=theme["text"],
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)
        self.batch_type_combo = ttk.Combobox(
            batch_row, textvariable=self.batch_type_var, width=26,
            font=("Microsoft YaHei UI", 9))
        self.batch_type_combo.bind("<<ComboboxSelected>>", self._on_batch_type)
        self.batch_type_combo.bind("<FocusOut>", self._on_batch_type)
        self.batch_type_combo.pack(side=tk.LEFT, padx=(8, 4))
        tk.Label(batch_row, text="版本", bg=theme["bg"], fg=theme["muted"],
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        self.batch_version_combo = ttk.Combobox(
            batch_row, textvariable=self.batch_version_var, width=24,
            font=("Microsoft YaHei UI", 9))
        self.batch_version_combo.pack(side=tk.LEFT, padx=(6, 6))
        tk.Button(batch_row, text="应用到勾选元素", command=self.apply_batch,
                  bg=theme["primary"], fg="#ffffff", relief=tk.FLAT, padx=12,
                  pady=2, cursor="hand2", font=("Microsoft YaHei UI", 9),
                  activebackground=theme.get("primary_hover", theme["primary"]),
                  ).pack(side=tk.LEFT)
        tk.Button(batch_row, text="清除勾选元素的逐元素设置",
                  command=self.clear_batch, bg=theme["card"], fg=theme["text"],
                  relief=tk.FLAT, padx=10, pady=2, cursor="hand2",
                  font=("Microsoft YaHei UI", 9),
                  activebackground=theme["secondary_active"]).pack(
            side=tk.LEFT, padx=(6, 0))

        tree_frame = tk.Frame(self, bg=theme["bg"])
        tree_frame.grid(row=4, column=0, sticky="nsew", padx=10, pady=(4, 2))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = ("check", "element", "kind", "type", "version", "source", "status")
        headings = {
            "check": "勾选", "element": "元素名", "kind": "类别",
            "type": "当前机型", "version": "当前版本", "source": "来源",
            "status": "校验状态",
        }
        widths = {"check": 48, "element": 130, "kind": 150, "type": 190,
                  "version": 210, "source": 190, "status": 220}
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings",
                                 height=10, selectmode="browse")
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(
                column, width=wt_dpi.scale(widths[column]), anchor="w",
                stretch=column not in ("check", "element"))
        vbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL,
                             command=self.tree.yview)
        self.tree.configure(yscrollcommand=vbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Button-1>", self._on_click)
        try:
            self.tree.tag_configure(
                "conflict", background=theme.get("danger_soft", "#fee2e2"),
                foreground=theme.get("danger_text", theme["danger"]))
        except Exception:  # noqa: BLE001 —— 主题不支持标签着色时只丢颜色
            pass

        bottom = tk.Frame(self, bg=theme["bg"])
        bottom.grid(row=5, column=0, sticky="ew", padx=10, pady=(0, 8))
        self.stale_button = tk.Button(
            bottom, text="清理旧项目遗留的元素键", command=self.drop_stale,
            bg=theme["card"], fg=theme["danger"], relief=tk.FLAT, padx=8, pady=1,
            cursor="hand2", font=("Microsoft YaHei UI", 8),
            activebackground=theme["secondary_active"], state=tk.DISABLED)
        self.stale_button.pack(side=tk.LEFT)
        tk.Label(bottom, textvariable=self.stale_var, bg=theme["bg"],
                 fg=theme["danger"], font=("Microsoft YaHei UI", 8),
                 anchor="w", justify="left").pack(side=tk.LEFT, padx=(6, 12))
        tk.Label(bottom, textvariable=self.status_var, bg=theme["bg"],
                 fg=theme["muted"], font=("Microsoft YaHei UI", 8),
                 anchor="w", justify="left").pack(side=tk.LEFT, fill=tk.X,
                                                  expand=True)

    # ── 渲染 ────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        if self._render_after_id is not None:
            try:
                self.after_cancel(self._render_after_id)
            except Exception:  # noqa: BLE001
                pass
            self._render_after_id = None
        plan = self.plan()
        self._last_plan = plan
        mixed = self.mode_var.get() == wwd.MIXED_TYPE_MODE_MIXED
        prefix = "" if mixed else "全场统一机型 | "
        self.summary_var.set(
            "{}机型数: {} | 版本组合(去重快照数): {} | 已覆盖: {}/{} | "
            "未覆盖/冲突: {}".format(
                prefix, plan["type_count"], plan["snapshot_count"],
                plan["covered"], plan["total"], plan["problems"]))
        if plan["stale"]:
            shown = "、".join(plan["stale"][:5])
            self.stale_var.set("旧项目遗留 {} 个元素键：{}{}".format(
                len(plan["stale"]), shown,
                "…" if len(plan["stale"]) > 5 else ""))
            self.stale_button.config(state=tk.NORMAL)
        else:
            self.stale_var.set("")
            self.stale_button.config(state=tk.DISABLED)
        self._sync_batch_choices(plan)
        self._sync_version_choices(plan)
        self._render_tree(plan)

    def _render_tree(self, plan) -> None:
        self.tree.delete(*self.tree.get_children())
        for row in self._visible_rows(plan):
            if row["explicit_version"]:
                version_text = row["explicit_version"]
            elif row["version"]:
                version_text = row["version"] + "（继承）"
            else:
                version_text = "自动（TOP1）" if row["type"] else "—"
            kind_text = ("绘图（应用于绘图）"
                         if row.get("kind") == wwd.MIXED_KIND_DRAWING
                         else "风机")
            values = (
                "☑" if row["element"] in self.checked else "☐",
                row["element"], kind_text, row["type"] or "—", version_text,
                row["source"], row["status"])
            tags = ("conflict",) if row["problem"] else ()
            self.tree.insert("", tk.END, iid=row["element"], values=values,
                             tags=tags)

    def _visible_rows(self, plan):
        query = str(self.filter_var.get() or "").strip().casefold()
        status_filter = self.status_filter.get()
        visible = []
        for row in plan["rows"]:
            if query and query not in row["element"].casefold():
                continue
            if status_filter == STATUS_FILTER_PROBLEMS and not row["problem"]:
                continue
            if status_filter == STATUS_FILTER_READY and row["problem"]:
                continue
            visible.append(row)
        return visible

    def _sync_batch_choices(self, plan) -> None:
        types = []
        for row in plan["rows"]:
            name = row["explicit_type"]
            if name and name not in types:
                types.append(name)
        global_type = str(self._global_type_getter() or "").strip()
        if global_type and global_type not in types:
            types.insert(0, global_type)
        for name in sorted(self.project_index):
            if name not in types:
                types.append(name)
        library = self._library_index_getter()
        if library:
            for name in sorted(library):
                if name not in types:
                    types.append(name)
        self.batch_type_combo["values"] = types

    def _sync_version_choices(self, plan=None) -> None:
        type_name = str(self.batch_type_var.get() or "").strip()
        versions = []
        if type_name:
            if type_name in self.project_index:
                versions.extend(sorted(self.project_index[type_name]))
            library = self._library_index_getter()
            if library and type_name in library:
                for name in sorted(library[type_name].get("versions", ())):
                    if name not in versions:
                        versions.append(name)
            for row in (plan or self._last_plan or {}).get("rows", ()):
                if (row["type"] == type_name and row["version"]
                        and row["version"] not in versions):
                    versions.append(row["version"])
        self.batch_version_combo["values"] = versions

    # ── 交互 ────────────────────────────────────────────────────────────
    def _on_mode_change(self) -> None:
        if self.mode_var.get() == wwd.MIXED_TYPE_MODE_MIXED:
            self.status_var.set("逐元素混排：勾选元素后批量设置机型/版本"
                                "（风机元素与绘图元素分开记录）。")
        elif (self.element_types or self.element_versions
              or self.mapping_types or self.mapping_versions):
            self.status_var.set(
                "已切回全场统一机型：保存后逐元素设置（含绘图机型）会被清除"
                "（保存前切回混排可恢复）。")
        else:
            self.status_var.set("")
        self.refresh()

    def _on_batch_type(self, _event=None) -> None:
        self._sync_version_choices()

    def _on_click(self, event) -> None:
        if self.mode_var.get() != wwd.MIXED_TYPE_MODE_MIXED:
            return
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        name = self.tree.identify_row(event.y)
        if name:
            self.toggle_checked(name)

    def toggle_checked(self, name) -> None:
        if self.mode_var.get() != wwd.MIXED_TYPE_MODE_MIXED:
            return
        name = str(name or "").strip()
        if not name:
            return
        if name in self.checked:
            self.checked.discard(name)
        else:
            self.checked.add(name)
        self.refresh()

    def select_visible(self) -> None:
        if self.mode_var.get() != wwd.MIXED_TYPE_MODE_MIXED:
            return
        plan = self.plan()
        for row in self._visible_rows(plan):
            self.checked.add(row["element"])
        self.refresh()

    def clear_checked(self) -> None:
        self.checked.clear()
        self.refresh()

    def drop_stale(self) -> None:
        drawing = self._drawing_element_names()
        for name in list(self.element_types):
            if name not in self.elements:
                self.element_types.pop(name, None)
        for name in list(self.element_versions):
            if name not in self.elements:
                self.element_versions.pop(name, None)
        for name in list(self.mapping_types):
            if name not in drawing:
                self.mapping_types.pop(name, None)
        for name in list(self.mapping_versions):
            if name not in drawing:
                self.mapping_versions.pop(name, None)
        self.refresh()
        self.status_var.set("已清理不在本项目的旧元素键。")

    def _all_elements(self):
        return list(self.elements) + self._drawing_element_names()

    def apply_batch(self, type_name=None, version=None) -> int:
        """把机型/版本写到已勾选元素（风机→elementTypes；绘图→mappingTypes）。"""
        if self.mode_var.get() != wwd.MIXED_TYPE_MODE_MIXED:
            self.status_var.set("先切到「逐元素混排」才能批量设置。")
            return 0
        type_name = (str(type_name).strip() if type_name is not None
                     else str(self.batch_type_var.get() or "").strip())
        version = (str(version).strip() if version is not None
                   else str(self.batch_version_var.get() or "").strip())
        targets = [name for name in self._all_elements() if name in self.checked]
        if not targets:
            self.status_var.set("先勾选元素（可用「全选当前筛选」）。")
            return 0
        if not type_name and not version:
            self.status_var.set("先填机型或版本再应用。")
            return 0
        for name in targets:
            if name in self._drawing_element_names():
                types_map, versions_map = self.mapping_types, self.mapping_versions
            else:
                types_map, versions_map = self.element_types, self.element_versions
            if type_name:
                types_map[name] = type_name
            if version:
                versions_map[name] = version
        self.status_var.set("已为 {} 个勾选元素设置{}。".format(
            len(targets), "机型 " + type_name if type_name else "版本 " + version))
        self.refresh()
        return len(targets)

    def clear_batch(self) -> int:
        targets = [name for name in self._all_elements() if name in self.checked]
        if not targets:
            self.status_var.set("先勾选元素。")
            return 0
        for name in targets:
            if name in self._drawing_element_names():
                self.mapping_types.pop(name, None)
                self.mapping_versions.pop(name, None)
            else:
                self.element_types.pop(name, None)
                self.element_versions.pop(name, None)
        self.status_var.set("已清除 {} 个勾选元素的逐元素设置。".format(len(targets)))
        self.refresh()
        return len(targets)

    def schedule_refresh(self) -> None:
        if self._render_after_id is not None:
            try:
                self.after_cancel(self._render_after_id)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._render_after_id = self.after(FILTER_DEBOUNCE_MS,
                                               self._flush_scheduled)
        except Exception:  # noqa: BLE001 —— 控件已销毁
            self._render_after_id = None

    def _flush_scheduled(self) -> None:
        self._render_after_id = None
        try:
            if not self.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        self.refresh()

    def destroy(self) -> None:
        if self._render_after_id is not None:
            try:
                self.after_cancel(self._render_after_id)
            except Exception:  # noqa: BLE001
                pass
            self._render_after_id = None
        super().destroy()

    def _params_snapshot(self) -> dict:
        return {
            wwd.MIXED_TYPE_MODE_KEY: self.mode_var.get(),
            wwd.MIXED_TYPE_PARAM_TYPES: dict(self.element_types),
            wwd.MIXED_TYPE_PARAM_VERSIONS: dict(self.element_versions),
            wwd.MIXED_TYPE_PARAM_MAPPING_TYPES: dict(self.mapping_types),
            wwd.MIXED_TYPE_PARAM_MAPPING_VERSIONS: dict(self.mapping_versions),
        }


__all__ = ["FILTER_DEBOUNCE_MS", "STATUS_FILTER_ALL", "STATUS_FILTER_CHOICES",
           "STATUS_FILTER_PROBLEMS", "STATUS_FILTER_READY", "MixedTypeSelector",
           "library_index"]