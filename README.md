# WT Automation

WT Automation is a Windows-focused automation toolkit for recording, editing, validating, and executing WT workflow steps. The project includes a Tkinter flow editor, Robot Framework resources, Python execution helpers, control-map/template assets, and tests for core conversion and logic.

> Document index (Chinese): see [`docs/README.md`](docs/README.md) — layered `docs/` taxonomy, repository-root script map, and known issues.

## Main Entry Points

- `WT_Launcher.py` - main launcher UI.
- `WT_Flow_Editor.py` - visual workflow editor.
- `WT_AUT_recorded.py` - recorded workflow execution entry point.
- `wt_flow_executor.py` - action execution and flow dispatch.
- `wt_flow_locator.py` - UI control locating and scoring.
- `flow_recorder_converter.py` - recorder-script to flow-definition conversion.

## Project Layout

- `resources/` - Robot Framework resource files.
- `control_maps/` - UI control-map definitions.
- `image_templates/` - image template assets.
- `flow_packages/` - reusable flow packages and registries.
- `samples/` - sample flows, recorder scripts, and legacy examples.
- `tests/` - pytest regression tests.
- `tools/ORC/` - bundled OCR/Tesseract runtime files.
- `docs/` - project documents and generated presentation/paper material.

## Local Setup

Install Python dependencies:

```powershell
pip install -r requirements-template-builder.txt
```

Optional: new standalone dialogs (coverage visualization, flow graph, advanced
full-chain parameters, step range selector, text reports) open PySide6 windows
when available (`pip install PySide6`). Without PySide6 they fall back to their
existing Tk versions; the coverage view also lists the fallback reason under
"未知项".

Run tests:

```powershell
pytest
```

Start the launcher:

```powershell
python WT_Launcher.py
```

## Secrets And Local State

Do not commit local API keys or runtime state. The repository ignores `launcher_state.json`, `.env*`, logs, caches, backup folders, debug screenshots, and generated artifacts by default.

API keys should be supplied through environment variables such as `VOLC_API_KEY` or `UI_TARS_API_KEY` when needed.

## Release Packaging

Build incremental or full release packages with `make_release.py` and verify caller-callee completeness with `check_release.py`:

```powershell
python make_release.py
python check_release.py release_out/<package>.zip
```

**Mandatory check**: Every release package must include the「调用方-被调方同包」检查结果 (`check_release.py` verifies all `WT_Launcher.py` `import mup_*` modules, referenced symbols, and transitive local dependencies, and `make_release.py` writes the result into `清单.txt`; packaging aborts if the check fails).

## AI Collaboration Workflow

All AI coding agents must follow the worktree-isolated workflow defined in [AGENTS.md](AGENTS.md): the main checkout (`main` branch) stays clean and publishable, each AI session works in its own git worktree on an `ai/session-N` branch, and only a human merges reviewed commits back to `main`.
