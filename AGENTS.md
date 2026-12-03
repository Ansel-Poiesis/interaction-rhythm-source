# Agent guide

This guide describes the public repository. It contains no machine-specific paths or private project records.

## Project map

- `main.py`, `stats.py`, `monitor.py`, `window.py`, `tray.py`: Windows desktop startup, `--background`/`--ui-window`/`--mcp` dispatch, local HTTP API, and low-overhead event collection.
- `db.py`: SQLite v2 fact tables, read-only URI mode (`mode=ro`), 2-day rollup retention, and indexed date queries.
- `interaction_rhythm/rhythm_analytics.py`: L1/L2 four-layer time, continuous work waves, app channel fingerprints, `A <-> B` switch loops, and 28-day multiplicative decomposition.
- `interaction_rhythm/mcp_server.py`: zero-dependency read-only stdio MCP server (7 tools, 2 prompts, 2 resources).
- `interaction_rhythm/report_prompt.py`: single source of truth for one-click Agent MCP setup & reporting methodology (`DR-REPORT-PROMPT/2.2`).
- `static/`: 520px light/dark web UI, bundled LXGW WenKai fonts, 12-date cache/prefetch, and MCP connect modal.
- `tests/`: automated checks with temporary databases and synthetic fixtures.
- `docs/`: user guide, data & privacy boundaries, source build guide, and release notes.

## Working safely

- Do not commit `data/`, `dist/`, `build/`, `.venv/`, `tmp/`, databases, logs, real screenshots, settings, exports, keys, or tokens.
- Do not launch the desktop app unless explicitly requested; a normal launch starts local activity collection.
- Use temporary directories and synthetic fixtures for all tests and screenshots.
- Public software version `v0.3.0` uses `APP_VERSION_EPOCH = 2` and keeps in-app automatic updates disabled by default.
- Verify license compatibility before adding any external code, font, image, or executable.

## Verification

Run `python -m pytest tests -q`, `python -m compileall -q .`, `node scripts/check_inline_js.js`, and `node scripts/test_frontend_loading.js`.
