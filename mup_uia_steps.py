# encoding: utf-8
"""UIA 操作台账：把探索过的 MUP GUI 步骤沉淀成可复用条目。

问题：每次做 GUI 验证都要重新 dump 整棵 UIA 树、重新找 automation_id/坐标，
探索结果散落在一次性脚本和报告里。本模块提供一个**轻量步骤注册表**，
只记录语义定位器、动作、前置/后置探针与证据，不保存整棵树。

设计边界
--------
- 不替代既有 ``control_maps/library``（控件扫描库）与 ``flow_packages``（完整流程）。
  台账条目通过 ``evidence`` 指回它们；台账只回答「这一步怎么做、做完看什么」。
- 不猜 automation_id：selector 必须来自实测树或 flow 记录；读不到就标
  ``status=unverified/blocked``，不写猜测值。
- 动作执行前必须过前置探针；元素 disabled / 不可见时**拒绝点击**，返回原因。
- 台账文件：``control_maps/uia_steps.json``；新增/更新用 ``upsert_step`` 或
  ``python mup_uia_steps.py add --file step.json``。

条目形状
--------
{
  "id": "mup.wt.open_module.single",
  "title": "从模块枢纽进入 WT 主面板",
  "status": "observed|verified|unverified|blocked",
  "window": {"process": "MUPSmartClient.exe"},
  "selector": {"automation_id": "...", "control_type": "Button",
               "name": "...", "name_contains": "...", "class_name": "..."},
  "action": {"kind": "click|double_click|invoke|select|keys",
             "anchor": "center", "offset": [0, 0], "button": "left",
             "keys": "..."},
  "preconditions": [{"kind": "present|enabled|visible", "selector": {...}}],
  "postconditions": [{"kind": "present|absent|enabled", "selector": {...},
                      "timeout_s": 20}],
  "evidence": {"source": "flow_packages/...#step_1", "tree": "...",
               "report": "...", "captured_at": "2026-11-11"},
  "notes": "..."
}
"""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parent
DEFAULT_REGISTRY = ROOT / "control_maps" / "uia_steps.json"

STATUSES = ("observed", "verified", "unverified", "blocked")
ACTION_KINDS = ("click", "double_click", "invoke", "select", "keys")
PROBE_KINDS = ("present", "enabled", "visible")
POST_KINDS = ("present", "absent", "enabled")


class RegistryError(ValueError):
    """台账/条目不符合契约。"""


@dataclass
class Check:
    kind: str
    ok: bool
    detail: str = ""


@dataclass
class StepResult:
    step_id: str
    ok: bool
    status: str
    checks: list[Check] = field(default_factory=list)
    action: str = ""
    error: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "ok": self.ok,
            "status": self.status,
            "checks": [{"kind": c.kind, "ok": c.ok, "detail": c.detail}
                       for c in self.checks],
            "action": self.action,
            "error": self.error,
            "evidence": self.evidence,
        }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RegistryError(message)


def _validate_selector(selector: Any, where: str) -> None:
    _require(isinstance(selector, dict) and selector, where + " 需要非空 selector")
    known = {"automation_id", "control_type", "name", "name_contains", "class_name"}
    unknown = set(selector) - known
    _require(not unknown, where + " 含未知 selector 键: " + ", ".join(sorted(unknown)))
    _require(any(k in selector for k in ("automation_id", "name", "name_contains")),
             where + " selector 至少要给 automation_id/name/name_contains 之一")
    for key, value in selector.items():
        _require(isinstance(value, str) and value.strip(),
                 where + " selector." + key + " 必须是非空字符串")


def validate_step(step: Any, where: str = "step") -> dict[str, Any]:
    _require(isinstance(step, dict), where + " 必须是 object")
    _require(isinstance(step.get("id"), str) and step["id"].strip(),
             where + " 缺少 id")
    _require(isinstance(step.get("title"), str) and step["title"].strip(),
             where + " 缺少 title")
    _require(step.get("status") in STATUSES,
             where + " status 必须是 " + "/".join(STATUSES))
    window = step.get("window")
    _require(isinstance(window, dict), where + " 缺少 window")
    _require(isinstance(window.get("process"), str) and window["process"].strip(),
             where + " window.process 必填")
    _validate_selector(step.get("selector"), where)

    action = step.get("action")
    _require(isinstance(action, dict), where + " 缺少 action")
    _require(action.get("kind") in ACTION_KINDS,
             where + " action.kind 必须是 " + "/".join(ACTION_KINDS))
    if action["kind"] == "keys":
        _require(isinstance(action.get("keys"), str) and action["keys"],
                 where + " keys 动作需要非空 action.keys")
    offset = action.get("offset")
    if offset is not None:
        _require(isinstance(offset, list) and len(offset) == 2
                 and all(isinstance(v, int) for v in offset),
                 where + " action.offset 需要 [dx, dy] 整数")

    for key, kinds in (("preconditions", PROBE_KINDS),
                       ("postconditions", POST_KINDS)):
        probes = step.get(key, [])
        _require(isinstance(probes, list), where + " " + key + " 必须是数组")
        for i, probe in enumerate(probes):
            label = where + " " + key + "[" + str(i) + "]"
            _require(isinstance(probe, dict), label + " 必须是 object")
            _require(probe.get("kind") in kinds,
                     label + " kind 必须是 " + "/".join(kinds))
            if "selector" in probe:
                _validate_selector(probe["selector"], label)

    evidence = step.get("evidence")
    _require(isinstance(evidence, dict) and evidence, where + " 缺少 evidence")
    _require(any(evidence.get(k) for k in ("source", "tree", "report")),
             where + " evidence 至少要给 source/tree/report 之一")

    notes = step.get("notes", "")
    _require(isinstance(notes, str), where + " notes 必须是字符串")
    return step


def validate_registry(data: Any) -> dict[str, Any]:
    _require(isinstance(data, dict), "台账根必须是 object")
    _require(data.get("schema") == 1, "台账 schema 必须为 1")
    steps = data.get("steps")
    _require(isinstance(steps, list) and steps, "台账 steps 必须是非空数组")
    seen: set[str] = set()
    for i, step in enumerate(steps):
        validate_step(step, "steps[" + str(i) + "]")
        if step["id"] in seen:
            raise RegistryError("重复 step id: " + step["id"])
        seen.add(step["id"])
    return data


def load_registry(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path else DEFAULT_REGISTRY
    data = json.loads(target.read_text(encoding="utf-8"))
    return validate_registry(data)


def get_step(registry: dict[str, Any], step_id: str) -> dict[str, Any]:
    for step in registry["steps"]:
        if step["id"] == step_id:
            return step
    raise KeyError(step_id)


def upsert_step(step: dict[str, Any], path: Path | str | None = None,
                replace: bool = False) -> dict[str, Any]:
    """新增/更新一条台账；整表重新校验后才落盘，避免写坏文件。"""
    target = Path(path) if path else DEFAULT_REGISTRY
    registry = load_registry(target)
    validate_step(step)
    existing = {s["id"]: i for i, s in enumerate(registry["steps"])}
    if step["id"] in existing and not replace:
        raise RegistryError("step id 已存在（要更新请 replace=True）: " + step["id"])
    if step["id"] in existing:
        registry["steps"][existing[step["id"]]] = step
    else:
        registry["steps"].append(step)
    validate_registry(registry)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    return step


# --- 运行时解析与执行 -------------------------------------------------------

def _info(element: Any) -> Any:
    return getattr(element, "element_info", None)


def _get(element: Any, name: str, default: Any = None) -> Any:
    try:
        value = getattr(element, name)
        return value() if callable(value) and name in (
            "is_enabled", "is_visible", "window_text", "rectangle") else value
    except Exception:
        return default


def element_matches(element: Any, selector: dict[str, Any]) -> bool:
    info = _info(element)
    if info is None:
        return False
    aid = getattr(info, "automation_id", "") or ""
    ctype = getattr(info, "control_type", "") or ""
    cls = getattr(info, "class_name", "") or ""
    try:
        text = element.window_text() or ""
    except Exception:
        text = ""
    if "automation_id" in selector and aid != selector["automation_id"]:
        return False
    if "control_type" in selector and ctype.lower() != selector["control_type"].lower():
        return False
    if "class_name" in selector and cls != selector["class_name"]:
        return False
    if "name" in selector and text.strip() != selector["name"]:
        return False
    if "name_contains" in selector and selector["name_contains"] not in text:
        return False
    return True


def find_element(window: Any, selector: dict[str, Any]) -> Any:
    for element in window.descendants():
        try:
            if element_matches(element, selector):
                return element
        except Exception:
            continue
    return None


def element_state(element: Any) -> dict[str, Any]:
    rect = _get(element, "rectangle")
    return {
        "enabled": bool(_get(element, "is_enabled", False)),
        "visible": bool(_get(element, "is_visible", True)),
        "rect": [getattr(rect, k, 0) for k in ("left", "top", "right", "bottom")]
        if rect is not None else None,
    }


def _center(rect: Any, offset: Iterable[int] = (0, 0)) -> tuple[int, int]:
    dx, dy = list(offset)
    return ((int(rect.left) + int(rect.right)) // 2 + int(dx),
            (int(rect.top) + int(rect.bottom)) // 2 + int(dy))


def _click(point: tuple[int, int], clicks: int, button: str = "left") -> None:
    import pyautogui  # 延迟导入：纯逻辑测试不需要真实鼠标

    if clicks >= 2:
        pyautogui.doubleClick(x=point[0], y=point[1], button=button)
    else:
        pyautogui.click(x=point[0], y=point[1], button=button)


def _check_probe(window: Any, probe: dict[str, Any]) -> Check:
    selector = probe.get("selector")
    kind = probe["kind"]
    if selector is None:
        raise RegistryError("probe 缺少 selector")
    element = find_element(window, selector)
    if kind == "present":
        return Check(kind, element is not None,
                     "found" if element is not None else "not found")
    if kind == "absent":
        return Check(kind, element is None,
                     "absent" if element is None else "still present")
    if element is None:
        return Check(kind, False, "not found")
    state = element_state(element)
    return Check(kind, bool(state.get(kind)), json.dumps(state, ensure_ascii=False))


def run_step(window: Any, step: dict[str, Any], dry_run: bool = False,
             click_fn: Optional[Callable[..., None]] = None,
             sleep_fn: Callable[[float], None] = time.sleep,
             clock_fn: Callable[[], float] = time.time) -> StepResult:
    """解析一条台账并执行；任何前置不满足都拒绝动作。"""
    validate_step(step)
    selector = step["selector"]
    element = find_element(window, selector)
    result = StepResult(step_id=step["id"], ok=False, status=step["status"],
                        evidence=step.get("evidence") or {})
    if element is None:
        result.checks.append(Check("present", False, "selector not found"))
        result.error = "not_found"
        return result
    state = element_state(element)
    result.checks.append(Check("present", True, json.dumps(state, ensure_ascii=False)))

    for probe in step.get("preconditions", []):
        probe = dict(probe)
        probe.setdefault("selector", selector)
        check = _check_probe(window, probe)
        result.checks.append(check)
        if not check.ok:
            result.error = "precondition_failed:" + check.kind
            return result

    action = step["action"]
    result.action = action["kind"]
    if dry_run:
        result.ok = True
        return result

    if action["kind"] in ("click", "double_click"):
        rect = _get(element, "rectangle")
        if rect is None:
            result.error = "no_rect"
            return result
        point = _center(rect, action.get("offset") or (0, 0))
        clicks = 2 if action["kind"] == "double_click" else int(action.get("clicks", 1))
        (click_fn or _click)(point, clicks, action.get("button", "left"))
    elif action["kind"] == "invoke":
        try:
            element.invoke()
        except Exception as exc:  # noqa: BLE001
            result.error = "invoke_failed:" + str(exc)
            return result
    elif action["kind"] == "select":
        try:
            element.select()
        except Exception as exc:  # noqa: BLE001
            result.error = "select_failed:" + str(exc)
            return result
    elif action["kind"] == "keys":
        try:
            window.type_keys(action["keys"])
        except Exception as exc:  # noqa: BLE001
            result.error = "keys_failed:" + str(exc)
            return result

    for probe in step.get("postconditions", []):
        probe = dict(probe)
        probe.setdefault("selector", selector)
        timeout = float(probe.get("timeout_s", 0) or 0)
        deadline = clock_fn() + timeout
        while True:
            check = _check_probe(window, probe)
            if check.ok or clock_fn() >= deadline:
                break
            sleep_fn(0.2)
        result.checks.append(check)
        if not check.ok:
            result.error = "postcondition_failed:" + check.kind
            return result

    result.ok = True
    return result


# --- CLI -------------------------------------------------------------------

def _cmd_list(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    for step in registry["steps"]:
        print("%-34s %-10s %s" % (step["id"], step["status"], step["title"]))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    print(json.dumps(get_step(registry, args.id), ensure_ascii=False, indent=2))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    print("[OK] %d steps, schema=%s" % (len(registry["steps"]), registry["schema"]))
    return 0


_EVIDENCE_PATH_KEYS = ("source", "tree", "report", "screenshot",
                       "click_log", "before_tree", "after_tree")
_EVIDENCE_SUFFIXES = (".json", ".md", ".png", ".txt", ".csv")


def _evidence_path_value(value: Any) -> Optional[str]:
    """从 evidence 值里取出可核对的本地路径；散文/占位文案返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if "needs real run" in text or text.startswith("http"):
        return None
    token = text.split()[0]
    for sep in ("（", "(", "#"):
        token = token.split(sep, 1)[0]
    token = token.rstrip("；;，,。")
    # 允许 ``path.json:123`` 这种行号引用（如 control_maps/standard/x.json:47632）
    head, sep, tail = token.rpartition(":")
    if sep and tail.isdigit() and head:
        token = head
    if "/" not in token and "\\" not in token:
        return None
    if not token.lower().endswith(_EVIDENCE_SUFFIXES):
        return None
    return token


def evidence_path_problems(registry: dict[str, Any],
                            root: Path | str | None = None) -> list[dict[str, str]]:
    """列出 evidence 里指向本地但已不存在的文件；只做体检，不改状态。"""
    base = Path(root) if root else ROOT
    problems: list[dict[str, str]] = []
    for step in registry["steps"]:
        evidence = step.get("evidence") or {}
        for key in _EVIDENCE_PATH_KEYS:
            token = _evidence_path_value(evidence.get(key))
            if token is None:
                continue
            path = Path(token)
            if not path.is_absolute():
                path = base / token
            if not path.exists():
                problems.append({"id": step["id"], "key": key, "value": token})
    return problems


def _cmd_check_evidence(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    problems = evidence_path_problems(registry, args.root)
    for item in problems:
        print("missing %-34s %-10s %s" % (item["id"], item["key"], item["value"]))
    print("[%s] %d steps, %d 条 evidence 路径缺失" %
          ("WARN" if problems else "OK", len(registry["steps"]), len(problems)))
    return 1 if problems else 0


def _cmd_add(args: argparse.Namespace) -> int:
    step = json.loads(Path(args.file).read_text(encoding="utf-8"))
    upsert_step(step, args.registry, replace=args.replace)
    print("[OK] upserted " + step["id"])
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from pywinauto import Application  # 延迟导入

    registry = load_registry(args.registry)
    step = get_step(registry, args.id)
    app = Application(backend="uia").connect(process=args.pid)
    window = app.windows()[0]
    result = run_step(window, step, dry_run=args.dry_run)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MUP UIA 操作台账")
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list").set_defaults(func=_cmd_list)
    sub.add_parser("validate").set_defaults(func=_cmd_validate)
    check = sub.add_parser("check-evidence",
                           help="只读体检：列出 evidence 指向但已不存在的文件")
    check.add_argument("--root", default=None,
                       help="相对路径的解析根（默认本仓库目录）")
    check.set_defaults(func=_cmd_check_evidence)
    show = sub.add_parser("show")
    show.add_argument("id")
    show.set_defaults(func=_cmd_show)
    add = sub.add_parser("add")
    add.add_argument("--file", required=True)
    add.add_argument("--replace", action="store_true")
    add.set_defaults(func=_cmd_add)
    run = sub.add_parser("run")
    run.add_argument("id")
    run.add_argument("--pid", type=int, required=True)
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=_cmd_run)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (RegistryError, KeyError, OSError, json.JSONDecodeError) as exc:
        print("[FAIL] " + str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
