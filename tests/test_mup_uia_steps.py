# encoding: utf-8
"""UIA 操作台账的契约与执行逻辑测试（不启动 MUP、不点真实鼠标）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mup_uia_steps as uia


class _Rect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class _Info:
    def __init__(self, automation_id="", control_type="", class_name=""):
        self.automation_id = automation_id
        self.control_type = control_type
        self.class_name = class_name


class _Element:
    def __init__(self, automation_id="", control_type="", class_name="",
                 text="", rect=None, enabled=True, visible=True):
        self.element_info = _Info(automation_id, control_type, class_name)
        self._text = text
        self._rect = rect or _Rect(0, 0, 100, 50)
        self._enabled = enabled
        self._visible = visible
        self.invoked = 0

    def window_text(self):
        return self._text

    def rectangle(self):
        return self._rect

    def is_enabled(self):
        return self._enabled

    def is_visible(self):
        return self._visible

    def invoke(self):
        self.invoked += 1


class _Window:
    def __init__(self, elements):
        self._elements = elements

    def descendants(self):
        return self._elements


def _step(**overrides):
    step = {
        "id": "test.step",
        "title": "test",
        "status": "observed",
        "window": {"process": "MUPSmartClient.exe"},
        "selector": {"automation_id": "A", "control_type": "Button"},
        "action": {"kind": "click", "button": "left", "clicks": 1},
        "preconditions": [{"kind": "present"}, {"kind": "enabled"}],
        "postconditions": [],
        "evidence": {"source": "test"},
    }
    step.update(overrides)
    return step


class RegistryContractTests(unittest.TestCase):
    def test_default_registry_is_valid_and_unique(self):
        registry = uia.load_registry()
        ids = [s["id"] for s in registry["steps"]]
        self.assertEqual(len(ids), len(set(ids)))
        for step in registry["steps"]:
            self.assertIn(step["status"], uia.STATUSES)
            self.assertTrue(step.get("evidence"))

    def test_known_steps_are_registered(self):
        registry = uia.load_registry()
        ids = {s["id"] for s in registry["steps"]}
        self.assertIn("mup.wt.open_module.single", ids)
        self.assertIn("mup.site.exit_editor", ids)
        self.assertIn("mup.mapping.open_editor", ids)

    def test_rejects_unknown_status(self):
        with self.assertRaises(uia.RegistryError):
            uia.validate_step(_step(status="maybe"))

    def test_rejects_missing_evidence(self):
        with self.assertRaises(uia.RegistryError):
            uia.validate_step(_step(evidence={}))

    def test_rejects_unknown_action(self):
        with self.assertRaises(uia.RegistryError):
            uia.validate_step(_step(action={"kind": "drag"}))

    def test_rejects_selector_without_stable_key(self):
        with self.assertRaises(uia.RegistryError):
            uia.validate_step(_step(selector={"control_type": "Button"}))

    def test_rejects_duplicate_ids_in_registry(self):
        data = {"schema": 1, "steps": [_step(), _step()]}
        with self.assertRaises(uia.RegistryError):
            uia.validate_registry(data)


class SelectorAndStateTests(unittest.TestCase):
    def test_matches_automation_id_type_and_name(self):
        el = _Element("A", "Button", text="OpenModule")
        self.assertTrue(uia.element_matches(
            el, {"automation_id": "A", "control_type": "button", "name": "OpenModule"}))
        self.assertFalse(uia.element_matches(el, {"automation_id": "B"}))

    def test_matches_name_contains_and_class(self):
        el = _Element("", "ListItem", class_name="RadListBoxItem", text="Mapping(1)")
        self.assertTrue(uia.element_matches(
            el, {"class_name": "RadListBoxItem", "name_contains": "Mapping(1)"}))

    def test_find_element_returns_first_match(self):
        first = _Element("A", "Button")
        second = _Element("A", "Button")
        self.assertIs(uia.find_element(_Window([first, second]), {"automation_id": "A"}),
                      first)

    def test_element_state_reads_enabled_visible_rect(self):
        el = _Element("A", "Button", rect=_Rect(10, 20, 30, 40),
                      enabled=False, visible=True)
        state = uia.element_state(el)
        self.assertFalse(state["enabled"])
        self.assertTrue(state["visible"])
        self.assertEqual(state["rect"], [10, 20, 30, 40])


class RunStepTests(unittest.TestCase):
    def test_click_uses_center_plus_offset(self):
        points = []
        el = _Element("A", "Button", rect=_Rect(10, 20, 30, 40))
        step = _step(action={"kind": "click", "offset": [5, -5], "clicks": 1})
        result = uia.run_step(_Window([el]), step,
                              click_fn=lambda p, c, b: points.append((p, c, b)))
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(points, [((25, 25), 1, "left")])

    def test_double_click_dispatches_two_clicks(self):
        points = []
        el = _Element("A", "Button", rect=_Rect(0, 0, 10, 10))
        step = _step(action={"kind": "double_click"})
        result = uia.run_step(_Window([el]), step,
                              click_fn=lambda p, c, b: points.append((p, c)))
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(points[0][1], 2)

    def test_refuses_click_when_disabled(self):
        points = []
        el = _Element("A", "Button", enabled=False)
        result = uia.run_step(_Window([el]), _step(),
                              click_fn=lambda *a: points.append(a))
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "precondition_failed:enabled")
        self.assertEqual(points, [])

    def test_refuses_click_when_not_visible(self):
        points = []
        el = _Element("A", "Button", visible=False)
        step = _step(preconditions=[{"kind": "present"}, {"kind": "visible"}])
        result = uia.run_step(_Window([el]), step,
                              click_fn=lambda *a: points.append(a))
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "precondition_failed:visible")
        self.assertEqual(points, [])

    def test_dry_run_resolves_without_clicking(self):
        points = []
        el = _Element("A", "Button")
        result = uia.run_step(_Window([el]), _step(), dry_run=True,
                              click_fn=lambda *a: points.append(a))
        self.assertTrue(result.ok)
        self.assertEqual(points, [])

    def test_missing_element_fails_closed(self):
        result = uia.run_step(_Window([]), _step(), click_fn=lambda *a: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "not_found")

    def test_postcondition_timeout_fails(self):
        el = _Element("A", "Button")
        step = _step(postconditions=[{
            "kind": "present",
            "selector": {"automation_id": "DashboardView_Button_Refresh"},
            "timeout_s": 0,
        }])
        result = uia.run_step(_Window([el]), step, click_fn=lambda *a: None,
                              clock_fn=lambda: 0.0)
        self.assertFalse(result.ok)
        self.assertTrue(result.error.startswith("postcondition_failed"))

    def test_invoke_uses_element_invoke(self):
        el = _Element("A", "Button")
        result = uia.run_step(_Window([el]), _step(action={"kind": "invoke"}))
        self.assertTrue(result.ok)
        self.assertEqual(el.invoked, 1)


class UpsertTests(unittest.TestCase):
    def test_upsert_adds_and_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "uia_steps.json"
            path.write_text(json.dumps({"schema": 1, "steps": [_step()]}),
                            encoding="utf-8")
            changed = _step(title="changed")
            with self.assertRaises(uia.RegistryError):
                uia.upsert_step(changed, path)
            uia.upsert_step(changed, path, replace=True)
            registry = uia.load_registry(path)
            self.assertEqual(registry["steps"][0]["title"], "changed")

    def test_upsert_rejects_invalid_entry_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "uia_steps.json"
            original = {"schema": 1, "steps": [_step()]}
            path.write_text(json.dumps(original), encoding="utf-8")
            with self.assertRaises(uia.RegistryError):
                uia.upsert_step(_step(id="bad", action={"kind": "drag"}), path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)


class EvidencePathCheckTests(unittest.TestCase):
    def _registry(self, evidence):
        return {"schema": 1, "steps": [_step(evidence=evidence)]}

    def test_existing_paths_and_placeholders_are_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tree.json").write_text("{}", encoding="utf-8")
            registry = self._registry({
                "tree": "tree.json",
                "report": "needs real run（下一次真机采集）",
                "source": "flow_packages/flow.json#step_1",
            })
            (Path(tmp) / "flow_packages").mkdir()
            (Path(tmp) / "flow_packages" / "flow.json").write_text("{}",
                                                                   encoding="utf-8")
            self.assertEqual(uia.evidence_path_problems(registry, tmp), [])

    def test_missing_paths_and_line_suffix_refs_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._registry({
                "tree": "control_maps/standard/总控件信息.json:47632",
                "screenshot": "_dispatch/gone.png",
            })
            problems = uia.evidence_path_problems(registry, tmp)
            self.assertEqual([(p["key"], p["value"]) for p in problems],
                             [("tree", "control_maps/standard/总控件信息.json"),
                              ("screenshot", "_dispatch/gone.png")])

    def test_prose_and_bare_tokens_are_not_treated_as_paths(self):
        registry = self._registry({
            "source": "mup_login_auto.py:421-451",
            "report": "现场记录",
        })
        self.assertEqual(uia.evidence_path_problems(registry, tempfile.gettempdir()),
                         [])

    def test_cli_exit_code_reflects_missing_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "uia_steps.json"
            path.write_text(json.dumps({"schema": 1, "steps": [
                _step(evidence={"tree": "_dispatch/missing.json"})]}), encoding="utf-8")
            self.assertEqual(uia.main(["--registry", str(path), "check-evidence",
                                       "--root", tmp]), 1)
            (Path(tmp) / "_dispatch").mkdir()
            (Path(tmp) / "_dispatch" / "missing.json").write_text("{}", encoding="utf-8")
            self.assertEqual(uia.main(["--registry", str(path), "check-evidence",
                                       "--root", tmp]), 0)


if __name__ == "__main__":
    unittest.main()
