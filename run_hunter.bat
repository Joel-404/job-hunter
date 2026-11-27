@echo off
REM Para el Programador de tareas: busqueda sin ventana, todo va a hunter_task.log
cd /d "%~dp0"
".venv\Scripts\python.exe" hunter.py --no-pause >> hunter_task.log 2>&1
