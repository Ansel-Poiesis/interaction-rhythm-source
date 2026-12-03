# Building from source

## Requirements

- Windows 10 or 11.
- Python 3.10 or later (CI runs on Python 3.11).
- Microsoft Edge WebView2 Runtime for the desktop UI window.
- Node.js for JavaScript syntax and frontend-loading regression checks.

## Create an environment

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

## Run checks

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m compileall -q config.py db.py diagnostics.py interaction_rhythm main.py mimo_client.py monitor.py settings.py startup_guard.py stats.py tray.py update_manager.py weekly_report.py window.py
node scripts/check_inline_js.js
node scripts/test_frontend_loading.js
```

All automated tests run against isolated temporary databases and synthetic fixtures.

## Run the desktop app or MCP server

Read [data and privacy](data-and-privacy.md) first. Starting the app activates local activity collection. For isolated development runs:

```powershell
$env:INTERACTION_RHYTHM_DATA_DIR = Join-Path $env:TEMP 'digital-rhythm-dev-data'
.\.venv\Scripts\python.exe main.py
```

To run the local read-only stdio MCP server directly from source:

```powershell
.\.venv\Scripts\python.exe main.py --mcp --data-dir "$env:INTERACTION_RHYTHM_DATA_DIR"
```

Public builds disable automatic in-app update feeds by default.
