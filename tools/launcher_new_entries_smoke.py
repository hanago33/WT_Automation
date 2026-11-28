#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""总控台新入口 GUI 冒烟（真实 Tk 控件，无显示器时自动降级并说明）。

与 tests/ 里纯函数单测的区别：这里**真实构建 Simple 面板**（工具条 + 8 张卡片 +
折叠区），断言按钮真的在布局里、折叠真的改变几何管理器状态、Excel 全链对话框
真的能构建出来并产出正确默认值。不连库、不写库、不启动 MUP。

跑法：
    python tools/launcher_new_entries_smoke.py
退出码：0 = 全 PASS；1 = 有 FAIL；2 = 环境无 Tk（此时打印手工点击清单）。

截图存 %TEMP%/launcher_new_entries_*.png（无显示器时跳过）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAILURES = []


def check(name, ok, detail=""):
    print("[{}] {}{}".format("PASS" if ok else "FAIL", name,
                             "  ({})".format(detail) if detail else ""))
    if not ok:
        FAILURES.append(name)
    return ok


MANUAL_CHECKLIST = """\
有显示器时的手工点击清单（本机无 Tk 时照此做）：
  1. python WT_Launcher.py
  2. Simple 模式顶部工具条：确认「清除」右侧有「⚡ Excel 全链」按钮
  3. 点「⚡ Excel 全链」→ 对话框应预填：
       项目文件夹 = 当前项目目录；模式 = 按项目生成；模板 = samples/e2e_fullchain_sample.xlsx
       工作簿路径 = <项目>/04-WT输出/<项目名>_全链_<时间戳>.xlsx
       目标副本库 = MUPLocalDb_verify；产物目录 = <项目>/04-WT输出/excel_chain_<时间戳>
       apply 不勾（dry-run）
  4. 把目标副本库改成 MUPLocalDb（生产）→ 点「开始」→ 必须弹「拒绝写入」
  5. terrain 卡片末尾有「更多 ▾」；默认收起；点开出现「⚡ 粗糙度数据层」；再点收起
  6. project 卡片「更多 ▾」→「⚡ 工程容器」
  7. comprehensive 卡片「更多 ▾」→「⚡ 限功率数据层」+「⚡ 大风场数据层」
  8. 每个新按钮点开 → 在「目标副本库」处取消 → 不应有任何写库动作、日志应无写库记录
"""


def main() -> int:
    try:
        import tkinter as tk
    except Exception as exc:
        print("SKIP: 无 tkinter 可用：{!r}".format(exc))
        print(MANUAL_CHECKLIST)
        return 2

    try:
        root = tk.Tk()
    except Exception as exc:
        print("SKIP: 无法创建 Tk 根窗口（无显示器？）：{!r}".format(exc))
        print(MANUAL_CHECKLIST)
        return 2

    root.withdraw()
    try:
        _run_checks(tk, root)
    except Exception:
        traceback.print_exc()
        FAILURES.append("冒烟脚本自身异常")
    finally:
        try:
            root.destroy()
        except Exception:
            pass

    print()
    if FAILURES:
        print("FAILED {} 项：{}".format(len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("全部通过。")
    return 0


def _run_checks(tk, root):
    from unittest.mock import MagicMock

    import wt_theme
    import WT_Launcher

    # ── 构建完整 Simple 面板（与 tests/test_launcher_datalayer_ui.py 同一范式）──
    app = object.__new__(WT_Launcher.LauncherApp)
    app.root = root
    app.theme = wt_theme.get_palette()
    app._simple_section_widgets = {}
    app._simple_cards = []
    app._log_all_lines = []
    app._append_log = MagicMock()
    app._set_datalayer_status = MagicMock()
    app._datalayer_dlg = MagicMock()
    app.project_work_dir = ""
    app.simple_mode_enabled = {}
    app.simple_mode_flows = {}
    app.chain_manifest = {}
    app.project_params = {}
    app.simple_remote_var = tk.BooleanVar(value=False)
    app.simple_workdir_label = None
    app._simple_set_status = MagicMock()
    app._simple_save_state = MagicMock()
    app._simple_refresh = MagicMock()
    app._simple_run_one = MagicMock()
    app._simple_on_toggle = MagicMock()
    app._simple_offline_export = MagicMock()
    app._simple_weather_data_layer = MagicMock()
    app._simple_turbine_data_layer = MagicMock()
    app._simple_terrain_data_layer = MagicMock()
    app._simple_site_data_layer = MagicMock()
    app._simple_element_data_layer = MagicMock()
    app._simple_mapping_data_layer = MagicMock()
    app._simple_cfd_data_layer = MagicMock()
    app._simple_comprehensive_data_layer = MagicMock()
    app._simple_excel_chain = MagicMock()
    app._simple_select_work_dir = MagicMock()
    app._simple_edit_project_params = MagicMock()
    app._simple_clear_work_dir = MagicMock()
    app._simple_import_flow = MagicMock()
    app._simple_import_excel = MagicMock()
    app._simple_export_flow = MagicMock()
    app._simple_edit_flow = MagicMock()
    app._simple_clear_flow = MagicMock()
    app._simple_stop_queue = MagicMock()
    app._simple_test_connection = MagicMock()
    app._submit_simple_to_remote_queue = MagicMock()
    app._submit_chain_to_remote_queue = MagicMock()
    app._on_simple_remote_mode_changed = MagicMock()
    app._run_simple_mode = MagicMock()
    app._open_flow_graph = MagicMock()
    app.open_task_queue = MagicMock()
    app._chain_default_flow = lambda k: ""
    app._simple_update_work_dir_label = MagicMock()

    container = tk.Frame(root)
    container.pack()
    try:
        app._build_simple_panel(container)
    except Exception:
        traceback.print_exc()
        FAILURES.append("构建 Simple 面板")
        return

    # ── A. 入口存在性 ──
    specs = getattr(app, "_simple_more_menu_specs", None) or []
    chain_entries = [spec for spec in specs
                     if spec and str(spec[0]).startswith("⚡ 全链构建")]
    check("A1 Excel 全链入口收进「更多」菜单", len(chain_entries) == 1)
    check("A2 不再有重复的常驻按钮",
          getattr(app, "btn_simple_excel_chain", None) is None)
    more = getattr(app, "btn_simple_more", None)
    check("A3 「更多」菜单按钮已在布局里",
          more is not None and more.winfo_manager() == "pack")

    expected_extra = {
        "terrain": ["⚡ 粗糙度数据层"],
        "project": ["⚡ 工程容器"],
        "comprehensive": ["⚡ 限功率数据层", "⚡ 大风场数据层"],
    }
    for key, texts in expected_extra.items():
        w = app._simple_section_widgets.get(key) or {}
        extra = w.get("datalayer_extra")
        if not check("A4 {} 卡片有折叠区".format(key), extra is not None):
            continue
        frame, more_btn = extra
        got = [c.cget("text") for c in frame.winfo_children()
               if isinstance(c, tk.Button)]
        check("A5 {} 折叠区按钮 {}".format(key, texts), got == texts, repr(got))
        check("A6 {} 默认收起".format(key), frame.winfo_manager() == "",
              repr(frame.winfo_manager()))
        check("A7 {} 「更多」按钮在布局里".format(key),
              more_btn.winfo_manager() == "pack")
        # 展开 / 收起往返
        more_btn.invoke()
        check("A8 {} 点开后在布局里".format(key), frame.winfo_manager() == "pack",
              repr(frame.winfo_manager()))
        check("A9 {} 点开后文案变「收起 ▴」".format(key),
              more_btn.cget("text") == "收起 ▴", repr(more_btn.cget("text")))
        more_btn.invoke()
        check("A10 {} 再点收起".format(key), frame.winfo_manager() == "",
              repr(frame.winfo_manager()))

    # ── B. Excel 全链纯 helper（不需要对话框）──
    check("B1 副本库白名单：生产库被拒",
          app._excel_chain_copy_db_ok("MUPLocalDb") is False)
    for suffix in ("_verify", "_test", "_sandbox"):
        check("B2 副本库放行 {}".format(suffix),
              app._excel_chain_copy_db_ok("MUPLocalDb_x" + suffix) is True)
    check("B3 空库名被拒", app._excel_chain_copy_db_ok("") is False)

    work_dir = tempfile.mkdtemp(prefix="smoke_workdir_")
    xlsx = app._excel_chain_default_xlsx(work_dir, "PROJ", "20260101_000000")
    check("B4 默认工作簿路径含 _全链_ 且 .xlsx 结尾",
          "_全链_" in xlsx and xlsx.endswith(".xlsx"), xlsx)
    check("B5 默认工作簿落在 04-WT输出 下",
          os.path.join("04-WT输出") in xlsx, xlsx)
    out = app._excel_chain_default_out_dir(work_dir, "20260101_000000")
    check("B6 默认产物目录含 excel_chain_", "excel_chain_" in out, out)

    for code, expect_ok in ((0, True), (2, False), (3, False)):
        text = app._excel_chain_status_text(code, "M.json")
        check("B7 exit={} 文案含退出码与 manifest".format(code),
              "exit={}".format(code) in text and "M.json" in text, text)

    # ── C. Excel 全链对话框（真实构建，用桩避免阻塞）──
    app.project_work_dir = work_dir
    _check_dialog(tk, app)

    # ── D. 截图 ──
    _screenshot(tk, root, container)


def _check_dialog(tk, app):
    """真实构建 Excel 全链对话框，断言默认值，然后程序化销毁（不阻塞）。"""
    import WT_Launcher

    captured = {}

    # 用 wait_window 的替身：对话框构建完就抓取控件状态并销毁，避免阻塞。
    real_wait = tk.Misc.wait_window

    def fake_wait(self, window=None):
        try:
            dlg = window
            if dlg is not None:
                captured["title"] = dlg.title()
                # 收集所有 Entry 的初始值
                entries = []
                def walk(w):
                    for child in w.winfo_children():
                        if isinstance(child, tk.Entry):
                            entries.append(child.get())
                        walk(child)
                walk(dlg)
                captured["entries"] = entries
                dlg.destroy()
        finally:
            pass

    tk.Misc.wait_window = fake_wait
    try:
        result = app._excel_chain_ask("Excel 全链")
    except Exception:
        traceback.print_exc()
        FAILURES.append("C1 对话框构建")
        return
    finally:
        tk.Misc.wait_window = real_wait

    check("C1 对话框标题含「Excel 全链」",
          "Excel 全链" in (captured.get("title") or ""), repr(captured.get("title")))
    entries = captured.get("entries") or []
    check("C2 对话框字段数 >= 8（项目/模板/工作簿/库/产物/vault/站点/综合）",
          len(entries) >= 8, "共 {} 个 Entry".format(len(entries)))
    joined = " | ".join(entries)
    # 副本 vault 是 apply 的硬前置（terrain/weather 都要求，且不得指向生产 vault）
    check("C2b 有副本 vault 字段且默认落在产物目录下",
          any("excel_chain_" in text and text.rstrip("\\/").endswith("vault")
              for text in entries),
          joined[:200])
    check("C3 默认模板指向 samples/e2e_fullchain_sample.xlsx",
          "e2e_fullchain_sample.xlsx" in joined, joined[:200])
    check("C4 默认副本库为 MUPLocalDb_verify",
          "MUPLocalDb_verify" in joined, joined[:200])
    check("C5 默认工作簿路径含 _全链_", "_全链_" in joined, joined[:200])
    # 程序化销毁后返回 None（未点「开始」），这是「取消」语义
    check("C6 未点开始时返回 None（取消语义）", result is None, repr(result))


def _screenshot(tk, root, container):
    """尽量截图；无显示器/无 PIL 时跳过，不算失败。"""
    path = os.path.join(tempfile.gettempdir(), "launcher_new_entries.png")
    try:
        root.deiconify()
        root.update()
        from PIL import ImageGrab  # noqa: F401
        x = root.winfo_rootx()
        y = root.winfo_rooty()
        w = max(root.winfo_width(), 400)
        h = max(root.winfo_height(), 300)
        ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(path)
        root.withdraw()
        print("[INFO] 截图已存：{}".format(path))
    except Exception as exc:
        try:
            root.withdraw()
        except Exception:
            pass
        print("[INFO] 跳过截图（{}）".format(exc))


if __name__ == "__main__":
    sys.exit(main())
