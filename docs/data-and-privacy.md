# Data and privacy

扣舷-数字节律 (Digital Rhythm) is a local-first Windows desktop tool. No project-hosted backend receives your activity data.

## Collected on the device

The collector stores 1-second aggregated counts of keyboard presses, mouse clicks, and scroll events, along with the foreground process name, executable path, foreground interval, and collector health state (running, locked, sleeping, degraded, unknown). The collector never reads typed characters, key codes, window titles, browser page content, mouse coordinates, or screenshots.

All runtime artifacts (`tracker.db`, `settings.json`, `icons/`, local diagnostics) stay inside the local data directory. Source runs default to `data/` under the repository; set `INTERACTION_RHYTHM_DATA_DIR` to an absolute path to isolate development or test runs.

Legacy databases imported from older versions may contain historical window-title values. Settings → Privacy provides a one-click action to clear those legacy values; newly collected records always store an empty title.

## Local read-only MCP access (`--mcp`)

`InteractionRhythm.exe --mcp` (or `python main.py --mcp`) exposes a local stdio Model Context Protocol server for AI Agents running on your own machine:

- Opens `tracker.db` strictly in SQLite read-only URI mode (`mode=ro` + `PRAGMA query_only=ON`).
- Returns only aggregated counts, four-layer durations, work waves, app fingerprints, switch loops, and 28-day baselines.
- Respects `hidden_apps` masking and never exposes typed text, window titles, cursor coordinates, executable paths, or API keys.
- Data shared with your chosen local or cloud AI Agent is governed by that client's own privacy policy once you invoke it.

## Optional in-app cloud AI replay

- Disabled by default when no API key is configured; local deterministic replay works completely offline.
- When you explicitly configure a provider and API key and request an AI replay, only the allowlisted aggregate summary (previewable in Settings) is sent to your chosen provider. It excludes key values, input text, executable paths, mouse coordinates, screenshots, window titles, and browser content.
- The legacy email-subscription subsystem and external mail CLI transport have been removed in `v0.3.0`.

## User controls

Users can keep the app 100% offline, mask sensitive applications via `hidden_apps`, export or back up local data, clear legacy titles, remove API keys, and completely stop collection at any time from the system tray menu.
