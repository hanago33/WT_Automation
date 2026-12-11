# encoding: utf-8
"""打包前自检：确认 payload 关键文件齐全，避免漏包。

用法（内网仓库根）：
    python installer\\检查payload.py

返回码：0 = 全部通过；1 = 有缺失（会列出缺什么、漏了会有什么后果）。
只读，不修改任何文件。
"""
from __future__ import annotations

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "installer", "payload", "app")
PYROOT = os.path.join(REPO, "installer", "payload", "python311")

# (分类, 相对路径, 缺失后果)
REQUIRED_APP = [
    ("入口", "WT_Launcher.py", "总控台无法启动"),
    ("入口", "WT_Flow_Editor.py", "流程编辑器打不开"),
    ("入口", "WT_AUT_recorded.py", "录制执行无法启动"),
    ("开屏", "wt_splash_screen.py", "开屏动画不显示"),
    ("开屏", "wt_splash_ipc.py", "开屏动画不显示（父进程无法拉起子进程）"),
    ("核心", "wt_flow_executor.py", "所有步骤执行失败"),
    ("核心", "wt_flow_locator.py", "控件定位失败"),
    ("核心", "wt_flow_validation.py", "流程校验不可用"),
    ("核心", "wt_theme.py", "界面主题降级/异常"),
    ("核心", "image_template_index.py", "图像模板索引不可用"),
    ("数据", "mup_sql.py", "所有数据库操作失败"),
    ("数据", "mup_profiles.py", "配置解析失败"),
    ("数据", "mup_excel_build.py", "Excel 建站链路不可用"),
    ("数据", "mup_library_catalog.py", "资料库目录功能缺失"),
    ("云图", "mup_cloudmap_render.py", "云图渲染不可用；综合4 后台 PNG 失败"),
    ("云图", "mup_cloudmap_viewer.py", "云图查看/编辑入口打不开"),
    ("导出", "mup_surfer_export.py", "综合结果 .dat 导出不可用"),
    ("导出", "mup_s4_surfer_pipeline.py", "综合4 后台 .dat + PNG 流水线不启动"),
    ("界面", "wt_msgbox_qt.py", "摘要/更多信息弹窗降级或异常"),
    ("资产", "data/china_admin", "覆盖图行政区位置图层不可用"),
    ("资产", "control_maps/standard", "标准控件库缺失，定位大面积失败"),
    ("资产", "control_maps/library", "自定义控件库缺失"),
    ("资产", "image_templates", "图像模板缺失，模板匹配失效"),
    ("资产", "flow_packages", "流程包缺失，示例流程不可用"),
    ("外部", "tools/ORC/tessdata", "Tesseract 语言包缺失，OCR 失效"),
    ("外部", "tools/mup_host/bin/MupSendHost.exe", "任务提交/结果拉取失效"),
    ("交付", "manifest.sha256", "无完整性清单，无法比对文件"),
]

REQUIRED_PY = [
    ("解释器", "python.exe", "所有脚本无法运行"),
    ("解释器", "pythonw.exe", "WTOutput.exe 无源可复制"),
    ("依赖", os.path.join("Lib", "site-packages", "PySide6", "__init__.py"),
     "开屏动画/云图查看器静默跳过；Qt 对话框降级为 Tk"),
    ("依赖", os.path.join("Lib", "site-packages", "PySide6", "plugins", "platforms", "qwindows.dll"),
     "报 'could not find or load the Qt platform plugin windows'"),
    ("依赖", os.path.join("Lib", "site-packages", "pywinauto", "__init__.py"),
     "桌面自动化全部失效"),
    ("依赖", os.path.join("Lib", "site-packages", "cv2", "__init__.py"),
     "图像识别失效"),
]

# 绝对不能出现在 payload 里的东西
FORBIDDEN = [
    ("密钥", "WT_AUTOMATION_Agent/_gui_config.json"),
    ("密钥", "WT_AUTOMATION_Agent/model_profiles.json"),
    ("凭据", "Password"),
    ("缓存", "__pycache__"),
    ("产物", "logs"),
]


def check(root: str, items, label: str) -> tuple[int, int]:
    print(f"\n[{label}] {root}")
    if not os.path.isdir(root):
        print("  FAIL - 目录不存在")
        return 0, len(items)
    ok = miss = 0
    for cat, rel, consequence in items:
        p = os.path.join(root, rel.replace("/", os.sep))
        if os.path.exists(p):
            ok += 1
        else:
            miss += 1
            print(f"  MISS  {cat:<6} {rel}")
            print(f"        -> {consequence}")
    print(f"  {ok} present, {miss} missing")
    return ok, miss


def check_forbidden() -> int:
    print(f"\n[敏感/缓存] {APP}")
    hits = 0
    for cat, rel in FORBIDDEN:
        p = os.path.join(APP, rel.replace("/", os.sep))
        if os.path.exists(p):
            hits += 1
            print(f"  HIT   {cat:<6} {rel}  <-- 不应出现在安装包里")
    if not hits:
        print("  clean")
    return hits


def manifest_count() -> int:
    p = os.path.join(APP, "manifest.sha256")
    if not os.path.isfile(p):
        return -1
    with open(p, encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


def main() -> int:
    print("=" * 66)
    print(" WT Automation 安装包 payload 自检")
    print("=" * 66)

    app_ok, app_miss = check(APP, REQUIRED_APP, "应用源码/资产")
    py_ok, py_miss = check(PYROOT, REQUIRED_PY, "便携 Python")
    forbidden = check_forbidden()

    n = manifest_count()
    print(f"\n[清单] manifest.sha256 条目数：{n if n >= 0 else '缺失'}")
    if 0 <= n < 400:
        print("  WARN - 条目数偏少，可能漏了大量源文件（正常应在 600 上下）")

    total_miss = app_miss + py_miss
    print("\n" + "=" * 66)
    if total_miss == 0 and forbidden == 0 and n >= 400:
        print(f" RESULT: PASS  (app {app_ok} 项 / python {py_ok} 项全部就绪)")
        print(" 可以执行 ISCC 编译。")
        return 0

    print(f" RESULT: FAIL  缺失 {total_miss} 项，敏感/缓存命中 {forbidden} 处，清单 {n} 条")
    if app_miss:
        print(" 提示：app 缺项多半是 准备payload.py 没跑完，或对应文件未被 git 跟踪。")
    if py_miss:
        print(" 提示：python 缺项说明 payload\\python311 复制不完整，重新整目录 robocopy。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
