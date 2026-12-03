# Changelog

## v0.3.0 — 2026-12-03

- **Native zero-dependency read-only MCP Server (`--mcp`)**:
  - Added SQLite read-only URI mode (`mode=ro` + `PRAGMA query_only=ON`) in `db.py` so MCP clients read `tracker.db` concurrently with zero write-lock contention.
  - Added `interaction_rhythm/mcp_server.py` implementing stdio JSON-RPC 2.0 (`2024-11-05` / `2025-03-26` / `2025-06-18`) with automatic newline/Content-Length framing and Windows `--noconsole` pipe recovery, exposing 7 read-only tools, 2 prompts, and 2 resources while honoring `hidden_apps` masking.
  - Added `interaction_rhythm/report_prompt.py` (`DR-REPORT-PROMPT/2.2`) as the single source of truth for the one-click "Copy prompt for Agent" setup & weekly reporting workflow (embedding local executable path, JSON/TOML configs, active paragraph breaks, and `DR-REPORT/1.0 + AB-LINE/0 + AB-VOICE/8` guardrails).
  - Upgraded Settings top section with one-click copy & 3-tab inspection modal (`All-in-One Prompt | JSON Config | Codex TOML`); retired the legacy email subscription subsystem and external `agently-cli` transport.
- **L1/L2/L3 Rhythm Analytics & Collector Accuracy**:
  - Added `interaction_rhythm/rhythm_analytics.py` for four-layer durations (wall foreground, true present, engaged input, trimmed idle dwell), full-day work waves (preserving up to 12 salient waves), app channel fingerprints, `A <-> B` switch loops, and 28-day multiplicative decomposition.
  - Upgraded `mimo_client.py` with 4-tool drill-down and numerical grounding checks; fixed midnight timezone splitting and Win11 `LockApp.exe`/display-off presence detection.
- **Low-RAM Daemon & Zero-Flicker Reveal**:
  - Split `--background` collector (~45 MB resident working set) from on-demand `--ui-window` with 5-minute warm-hide caching and automatic WebView2 teardown; added first-paint `window.__DR_BOOTSTRAP__` theme injection and 2-day SQLite rollup retention.
- **GitHub Homepage Redesign & Public Portable Package**:
  - Added light/dark adaptive SVG hero & MCP flow diagrams, high-DPI synthetic-fixture 3-screen showcases, social preview cover, refreshed documentation, and clean Windows x64 portable ZIP (`interaction-rhythm-v0.3.0-windows-x64.zip`, SHA-256 `fad6a2518856e7de2d0fef0d7f7b74afad0d8a4b2046406deaf22a9ed254d19d`).

## v0.2.0 — 2026-11-27

- **Date-switching & large-database query optimization**:
  - Added three idempotent SQLite indexes (`idx_app_usage_end_start`, `idx_fg_ended_started`, `idx_obs_comp_ended_started`) and `PRAGMA busy_timeout=5000` on main and worker connections while preserving `schema_version = 2`.
  - Rewrote point-timestamp lookups in `db.py` (`_hourly_table`, `app_chart`, `hour_detail`, `daily_summary`, `app_detail`) to index-friendly range predicates, merged redundant scans in `day_stats` and `day_metrics`, split open-session (`end IS NULL`) queries with O(1) index selection and deterministic ordering in `_app_usage_for_day`, and replaced correlated `NOT EXISTS` / monthly loops in `month_heatmap`, `year_heatmap`, and `daily_keystrokes` with single-range scans plus in-memory archive merge.
  - Added `tests/test_date_query_optimization.py` covering `EXPLAIN QUERY PLAN` regression assertions, `busy_timeout`, open-session boundaries, and archive deduplication.
- **Progressive date switching on the frontend**:
  - Split primary dashboard sections (day summary, 6-day heatmap, app list) to render independently without waiting on `/api/agent/observations`.
  - Added a 12-date in-memory cache, adjacent-date prefetching, `AbortController` request cancellation, and date/sequence stale-response guards (`scripts/test_frontend_loading.js` and `tests/test_frontend_loading.py`).
  - Removed a stray closing `</script>` tag in `static/index.html` and extended `scripts/check_inline_js.js` to validate balanced `<script>` tags.
- **Collector & runtime reliability**:
  - Added bounded startup port-conflict retry in background mode (`main.py`), exception isolation with `degraded` state recording in `WindowMonitor` and `SystemStateMonitor` (`monitor.py`), read-only `DB.path` access, and `date` parameter validation for `/api/app-analysis`.
  - Included user guide, privacy-safe bug-reporting guide, structured GitHub issue template, and automated-test policy clarifications.
- This source release does not include a Windows installer or portable binary.

## v0.1.0 — 2026-11-10

- First public software source snapshot; application version metadata is v0.1.0 (epoch 2).
- Added a persistent Ansel / keeppoiesis.com watermark to the desktop interface.
- Published under MIT, with separate notices for third-party fonts and optional components.
- Removed private machine identity and default private update-feed references from source builds.
- Replaced internal research-context cards in the weekly report with project-authored interpretation rules.
- This source release does not include a Windows installer or portable binary.
