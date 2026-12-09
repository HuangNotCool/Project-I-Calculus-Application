@echo off
cd /d "%~dp0"
if exist "env\Scripts\pythonw.exe" (
    start "" "env\Scripts\pythonw.exe" "simulate_gui.py"
) else if exist "env\Scripts\python.exe" (
    start "" "env\Scripts\python.exe" "simulate_gui.py"
) else (
    start "" pythonw "simulate_gui.py"
)
