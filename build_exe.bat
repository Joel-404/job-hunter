@echo off

REM Regenera JobHunter.exe (ventana) despues de editar gui.py o hunter.py

cd /d "%~dp0"

".venv\Scripts\python.exe" -m pip install -q pyinstaller

".venv\Scripts\python.exe" -m PyInstaller --onefile --windowed --name JobHunter --collect-all curl_cffi --collect-submodules jobspy --hidden-import hunter --hidden-import boards --noconfirm --clean gui.py

move /Y dist\JobHunter.exe JobHunter.exe

rmdir /S /Q build dist

del JobHunter.spec

echo Listo: JobHunter.exe actualizado

pause

