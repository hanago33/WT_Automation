# encoding: utf-8
"""MUP 冷启动登录自动化（UIA）。

用途：MUPSmartClient 冷启动后停在自绘登录页（用户名/密码/登录 都是 TextBlock），
pywinauto 的 UIA 树里没有 Edit 控件；本模块用"标签坐标 -> 点击 -> 全选清空 -> 键入"完成登录。

安全：密码只从环境变量 MUP_PASSWORD 读，不落盘、不打印、不写 user.config。
第三步（登录后进入站点主面板）的 WT 节点定位器在 ``WT_NODE_LOCATOR`` 配置；
未填 automation id 时退回已实测的绿色弧兜底。

用法：
    set MUP_PASSWORD=...
    python mup_login_auto.py [--timeout 120]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import time
from dataclasses import dataclass

from pywinauto import Application, mouse
from pywinauto.base_wrapper import ElementNotEnabled, ElementNotVisible, InvalidElement

# 冷启动时"元素已在 UIA 树里、但还没翻成可见/可操作"的异常。三者都是 RuntimeError
# 的子类且 str() 为空，直接上抛会让调用方打印出空原因（2026-11-17 实测）。
_NOT_READY_ERRORS = (ElementNotVisible, ElementNotEnabled, InvalidElement)

# WT 节点定位器的合法类型：automation id / 控件文本 / 屏幕坐标。
WT_LOCATOR_KINDS = ("automation_id", "name", "point")


@dataclass(frozen=True)
class WtNodeLocator:
    """WT 节点（模块枢纽里的绿弧 + 风机图标）的定位描述。

    kind:
      - "automation_id": value 为 UIA AutomationId，最稳，优先使用。
      - "name":          value 为控件文本（精确匹配）。
      - "point":         value 为 (x, y) 屏幕像素坐标，仅在拿不到 id 时使用。

    offset: automation_id/name 命中后相对控件中心的落点偏移 (dx, dy)，
      对应 flow 录制的 click_relative_anchor；point 定位是绝对坐标，不参与。
    clicks: 点击次数，1=单击，2=双击（对应 flow 录制的 clickKind）。
    """

    kind: str
    value: str | tuple[int, int] | None = None
    offset: tuple[int, int] | None = None
    clicks: int = 1

    def __post_init__(self) -> None:
        if self.kind not in WT_LOCATOR_KINDS:
            raise ValueError("未知 WT 定位类型: " + repr(self.kind))
        if self.kind == "point" and self.value not in (None, ""):
            if not (isinstance(self.value, (tuple, list)) and len(self.value) == 2):
                raise ValueError("point 定位需要 (x, y)")
        if self.offset is not None and not (
            isinstance(self.offset, (tuple, list)) and len(self.offset) == 2
        ):
            raise ValueError("offset 需要 (dx, dy)")
        if not isinstance(self.clicks, int) or isinstance(self.clicks, bool) or self.clicks < 1:
            raise ValueError("clicks 需要 >=1 的整数")


# === 唯一配置点：拿到 WT 节点 AutomationId 后只改这一行的配置 ===
# 已确认锚点：主面板模块枢纽的「WT」卡片 =
#   automationId=MainPage_Button_Microscale, controlName='Open Module 按钮',
#   uiPath=Window_Main > MUPHomePageMainView > OpenModule,
#   子节点含 'WT' / 'WT微尺度模拟' TextBlock。
# 证据：flow_packages/flow_definition_创建一个新建模.json step_1「点击-WT」
#   （实测卡片包围盒 [1447,743,1867,1034]，中心 (1657, 888)）。
# 策略对齐注记：
#   - 记录证据 step_1 为双击（clickKind="double"，offset=(88, 24) 落在 TextBlock 中心 (1745, 912)）；
#   - 现有实现按 WPF Button Invoke 语义默认单击卡片中心 (1657, 888)，真机待验；可由 clicks=2 显式切双击；
#   - value 为空时退回绿色弧兜底。
WT_NODE_LOCATOR = WtNodeLocator(kind="automation_id", value="MainPage_Button_Microscale", clicks=1)

SPECIAL = {
    "{": "{{}", "}": "{}}", "+": "{+}", "^": "{^}", "%": "{%}",
    "~": "{~}", "(": "{(}", ")": "{)}", "[": "{[}", "]": "{]}",
}


def _escape(text: str) -> str:
    return "".join(SPECIAL.get(ch, ch) for ch in text)


def _mup_pids() -> list[int]:
    try:
        out = subprocess.check_output(
            'tasklist /FI "IMAGENAME eq MUPSmartClient.exe" /FO CSV /NH',
            shell=True,
        ).decode("gbk", "ignore")
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split(",")]
        if len(parts) > 1 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def _is_element_visible(elem) -> bool:
    """检查元素是否在屏幕上可见（非离屏且可见）。

    兼容 pywinauto 真实 UIA 控件（UIAWrapper / UIAElementInfo）与单测 Mock。
    """
    try:
        if hasattr(elem, "is_visible") and callable(elem.is_visible):
            if not elem.is_visible():
                return False
    except Exception:
        pass

    try:
        off = getattr(elem, "is_offscreen", None)
        if callable(off):
            if off():
                return False
        elif isinstance(off, bool):
            if off:
                return False
    except Exception:
        pass

    try:
        info = getattr(elem, "element_info", None)
        if info is not None:
            if hasattr(info, "visible"):
                v = info.visible
                if not (v() if callable(v) else v):
                    return False
            off_info = getattr(info, "is_offscreen", None)
            if callable(off_info):
                if off_info():
                    return False
            elif isinstance(off_info, bool) and off_info:
                return False
    except Exception:
        pass

    return True


def _find_element_by_automation_id(w, automation_id: str):
    for d in w.descendants():
        try:
            if (d.element_info.automation_id or "") == automation_id:
                return d
        except Exception:
            pass
    return None


def _find_element_by_text(w, text: str):
    for d in w.descendants():
        try:
            if d.window_text().strip() == text:
                return d
        except Exception:
            pass
    return None


def _rect_by_text(w, text: str):
    elem = _find_element_by_text(w, text)
    if elem is not None:
        try:
            return elem.rectangle()
        except Exception:
            pass
    return None


def _rect_by_automation_id(w, automation_id: str):
    elem = _find_element_by_automation_id(w, automation_id)
    if elem is not None:
        try:
            r = elem.rectangle()
            if r.right > r.left and r.bottom > r.top:
                return r
        except Exception:
            pass
    return None


def _center(rect) -> tuple[int, int]:
    return ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)


def resolve_wt_target_detail(w, locator: WtNodeLocator | None = None) -> tuple[tuple[int, int] | None, str]:
    """把 WT 定位器解析成 (屏幕点击坐标, 状态原因)。

    状态原因：
      - "ok": 成功解析出有效在屏坐标。
      - "empty_value": locator.value 未配置或为空字符串。
      - "not_found": 在当前 UIA 树中未找到匹配元素。
      - "offscreen": 找到匹配元素，但处于 IsOffscreen / 不可见状态。
      - "empty_rect": 找到匹配元素，但其包围盒为空 (width <= 0 或 height <= 0)。
    """
    locator = WT_NODE_LOCATOR if locator is None else locator
    if locator.value in (None, ""):
        return None, "empty_value"
    if locator.kind == "point":
        pt = (int(locator.value[0]), int(locator.value[1]))
        return pt, "ok"

    if locator.kind == "automation_id":
        elem = _find_element_by_automation_id(w, str(locator.value))
    else:
        elem = _find_element_by_text(w, str(locator.value))

    if elem is None:
        return None, "not_found"

    if not _is_element_visible(elem):
        return None, "offscreen"

    try:
        r = elem.rectangle()
    except Exception:
        return None, "empty_rect"

    if r is None or r.right <= r.left or r.bottom <= r.top:
        return None, "empty_rect"

    target = _center(r)
    if locator.offset is not None:
        target = (target[0] + int(locator.offset[0]), target[1] + int(locator.offset[1]))
    return target, "ok"


def resolve_wt_target(w, locator: WtNodeLocator | None = None):
    """把 WT 定位器解析成屏幕点击点；解析不到或离屏返回 None。

    纯解析、不点击，便于在不启动 GUI 的单测里验证接线。
    若控件离屏或包围盒无效，返回 None（详细诊断可调 resolve_wt_target_detail）。
    """
    target, _status = resolve_wt_target_detail(w, locator)
    return target


# 进入 WT 模块的判据不能只看主面板按钮：WT 卡片打开的是**模块**，模块会恢复上次
# 活动页签（可能是站点编辑页/GeoData），此时 DashboardView_Button_Refresh 不存在。
# 模块根可见就说明已经进入 WT；Refresh 保留作兼容判据。
_MODULE_READY_AUTOMATION_IDS = (
    "DashboardView_Button_Refresh",
    "MicroScaleMainView_View_Main",
    "MicroScale_TabControl_Site",
)

# 2026-11-14：登录成功的**正证据**。此前 login() 把「登录页三件套找不到」当成已登录，
# UIA 还没渲染出来或 MUP 停在半启动状态时会误报成功（切库工具 `logged_in: true`
# 但界面仍在登录页）。这里只认主界面控件：模块枢纽卡片（登录后第一屏）或主视图。
_MAIN_WINDOW_AUTOMATION_IDS = ("MainPage_Button_Microscale",)
_MAIN_WINDOW_AUTOMATION_PREFIXES = ("MainPage_Button_", "MainView_", "DashboardView_",
                                    "MicroScaleMainView_")


def _main_window_ready(w) -> bool:
    """主界面正证据：模块枢纽卡片或主视图控件在场且可见。

    只看「登录页控件消失」不算成功——那是负证据，渲染空窗/半启动都能满足。
    """
    for d in w.descendants():
        try:
            aid = d.element_info.automation_id or ""
            if not (aid in _MAIN_WINDOW_AUTOMATION_IDS
                    or aid.startswith(_MAIN_WINDOW_AUTOMATION_PREFIXES)):
                continue
            try:
                if d.is_visible() is False:
                    continue
            except Exception:
                pass
            return True
        except Exception:
            pass
    return False


def _dashboard_ready(w) -> bool:
    for d in w.descendants():
        try:
            if d.element_info.automation_id not in _MODULE_READY_AUTOMATION_IDS:
                continue
            try:
                if d.is_visible() is False:
                    continue
            except Exception:
                pass
            return True
        except Exception:
            pass
    return False


def _green_node_center():
    """在屏幕中找 WT 绿色弧节点（绿色像素最大簇）的质心。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        w, h = img.size
        px = img.load()
        pts = []
        for y in range(0, h, 2):
            for x in range(0, w, 2):
                r, g, b = px[x, y][:3]
                if g > 110 and g > r + 40 and g > b + 40:
                    pts.append((x, y))
        if len(pts) < 200:
            return None
        # 取最大簇：简单按 100px 网格分箱
        from collections import Counter
        bins = Counter(((x // 100) * 100, (y // 100) * 100) for x, y in pts)
        (bx, by), _n = bins.most_common(1)[0]
        cluster = [(x, y) for x, y in pts if bx <= x < bx + 100 and by <= y < by + 100]
        if not cluster:
            return None
        return (sum(p[0] for p in cluster) // len(cluster),
                sum(p[1] for p in cluster) // len(cluster))
    except Exception:
        return None


def _click_and_wait_dashboard(app, point, timeout: float, clicks: int = 1) -> bool:
    try:
        w = app.windows()[0]
        w.set_focus()
        if clicks == 2:
            mouse.double_click(button="left", coords=point)
        else:
            mouse.click(button="left", coords=point)
    except Exception:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _dashboard_ready(app.windows()[0]):
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def enter_dashboard(app, timeout: int = 60,
                    wt_locator: WtNodeLocator | None = None) -> bool:
    """第三步：登录后从模块枢纽进入 WT 模块。

    定位顺序：显式 WT 节点定位器 -> （仅未配置/未命中时）绿色弧像素兜底 -> 失败。
    不再点 Central（实测进入的是项目列表，不是 WT 模块）。

    **已点击定位器但未进入模块时不再做像素兜底**：点击本身已经改动了页面，
    再用绿色弧盲点容易把页面带偏（实测点到 GeoData）。进入判据用模块根，
    而不是只看主面板按钮（模块会恢复上次活动页签）。
    """
    w = app.windows()[0]
    if _dashboard_ready(w):
        return True

    locator = WT_NODE_LOCATOR if wt_locator is None else wt_locator
    target, status = resolve_wt_target_detail(w, locator)
    if status == "ok" and target is not None:
        clicks = getattr(locator, "clicks", 1)
        wait_time = min(20, timeout)
        ok = (_click_and_wait_dashboard(app, target, wait_time, clicks=clicks)
              if clicks != 1 else
              _click_and_wait_dashboard(app, target, wait_time))
        if ok:
            return True
        print("[WARN] WT 节点已点击但未进入 WT 模块，停止（不再做像素兜底，避免把页面带偏）: "
              + locator.kind + "=" + repr(locator.value))
        return False
    elif status == "offscreen":
        print("[WARN] WT 节点已找到但处于离屏/不可见状态 (IsOffscreen=True)，"
              "跳过点击: " + locator.kind + "=" + repr(locator.value))
        return False
    elif status == "empty_rect":
        print("[WARN] WT 节点包围盒为空，跳过点击: "
              + locator.kind + "=" + repr(locator.value))
        return False
    elif locator.value in (None, ""):
        print("[INFO] WT_NODE_LOCATOR 未配置（占位空值），使用绿色弧兜底")
    else:
        print("[WARN] WT 节点定位未命中，改试绿色弧兜底: "
              + locator.kind + "=" + repr(locator.value))

    center = _green_node_center()
    if center is not None:
        if _click_and_wait_dashboard(app, center, min(20, timeout)):
            return True
    return False


def login(timeout: int = 120, password: str | None = None, pid: int | None = None,
          dashboard: bool = True,
          wt_locator: WtNodeLocator | None = None) -> bool:
    password = password if password is not None else os.environ.get("MUP_PASSWORD", "")
    if not password:
        raise RuntimeError("MUP_PASSWORD 未设置")

    deadline = time.time() + timeout
    pids = [pid] if pid else _mup_pids()
    while not pids and time.time() < deadline:
        time.sleep(2)
        pids = _mup_pids()
    if not pids:
        raise RuntimeError("MUPSmartClient 未启动")

    app = Application(backend="uia").connect(process=pids[0])
    while time.time() < deadline:
        try:
            w = app.windows()[0]
        except Exception:
            time.sleep(2)
            continue
        user = _rect_by_text(w, "用户名")
        pwd = _rect_by_text(w, "密码")
        btn = _rect_by_text(w, "登录")
        if not (user and pwd and btn):
            # 2026-11-14：不再把「登录页控件找不到」直接当成功（UIA 未就绪/半启动会误报）。
            # 只认主界面正证据；没有就继续等，超时返回 False（fail-closed）。
            if _main_window_ready(w):
                if dashboard:
                    return enter_dashboard(app, timeout=max(30, timeout // 2),
                                           wt_locator=wt_locator)
                return True
            time.sleep(2)
            continue
        try:
            w.set_focus()
            time.sleep(0.4)
            # 用户名：点击 -> 全选 -> 删除 -> 输入
            mouse.click(button="left", coords=((user.left + user.right) // 2, user.bottom - 4))
            time.sleep(0.3)
            w.type_keys("^a", pause=0.05)
            w.type_keys("{DELETE}", pause=0.05)
            w.type_keys("admin", with_spaces=True, pause=0.03)
            time.sleep(0.3)
            # 密码：同样先清空
            mouse.click(button="left", coords=((pwd.left + pwd.right) // 2, pwd.bottom - 4))
            time.sleep(0.3)
            w.type_keys("^a", pause=0.05)
            w.type_keys("{DELETE}", pause=0.05)
            w.type_keys(_escape(password), with_spaces=True, pause=0.03)
            time.sleep(0.3)
            mouse.click(button="left", coords=((btn.left + btn.right) // 2, (btn.top + btn.bottom) // 2))
            time.sleep(6)
        except _NOT_READY_ERRORS as exc:
            # 冷启动竞态（2026-11-17 实测）：登录页控件已经能被 _rect_by_text 找到（UIA 树里有），
            # 但还没翻成可见/可操作；此时 type_keys 的 verify_actionable() 抛
            # ElementNotVisible()/ElementNotEnabled()，它们的 str() 是空的——上层
            # 只打印 "[FAIL] 启动/登录失败: " 后面什么都没有，看起来像未知故障。
            # 这不是登录失败，是"还没准备好"：等下一轮重试即可（deadline 仍然生效）。
            # 真的超时会在循环末尾返回 False，调用方据此报错。
            # 只捕获这三个"元素状态还没就绪"的异常，其余异常照常上抛，不掩盖真缺陷。
            print("[INFO] 登录页控件尚未可操作，等待重试: "
                  + type(exc).__name__ + (" (" + str(exc) + ")" if str(exc) else ""))
            time.sleep(2)
            continue
        # 2026-11-14：成功判据从「登录页消失」改为「主界面正证据在场」。
        if _main_window_ready(app.windows()[0]):
            if dashboard:
                return enter_dashboard(app, timeout=max(30, timeout // 2),
                                       wt_locator=wt_locator)
            return True
        time.sleep(2)
    return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="MUP 冷启动登录自动化")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--pid", type=int)
    p.add_argument("--no-dashboard", action="store_true")
    args = p.parse_args(argv)
    try:
        ok = login(timeout=args.timeout, pid=args.pid, dashboard=not args.no_dashboard)
    except Exception as exc:
        print("[FAIL] " + (str(exc) or type(exc).__name__))
        return 2
    print("[OK] logged in" if ok else "[FAIL] login not completed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
