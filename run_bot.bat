@echo off
rem Runs ADAMA with the project's virtual environment. Close this window (or press Ctrl+C) to stop the bot.
title ADAMA
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
	echo No virtual environment found in "%~dp0.venv".
	echo Create it first: python -m venv .venv, then .venv\Scripts\pip install -e .
	pause
	exit /b 1
)

".venv\Scripts\python.exe" -m adama.main
echo.
echo ADAMA has stopped (exit code %errorlevel%).
pause
