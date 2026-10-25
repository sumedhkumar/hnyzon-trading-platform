@echo off
REM Start Hnyzon locally: connect MT5 + TradingView on the first screen, then it starts.
set UV_PROJECT_ENVIRONMENT=%USERPROFILE%\.venvs\hnyzon
cd /d "%~dp0"
uv run python scripts/run_local.py %*
