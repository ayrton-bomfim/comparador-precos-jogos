@echo off
setlocal
rem Gera "DESCTRL Manager.exe" nesta pasta (um arquivo so) e apaga os temporarios.
rem Feche o Manager antes de rodar.
cd /d "%~dp0"
py -m pip install -r requirements-manager.txt
if errorlevel 1 (
    echo ERRO: falha ao instalar dependencias.
    pause
    exit /b 1
)
set "TEMPORARIO=%TEMP%\desctrl-manager-build"
py -m PyInstaller --noconfirm --clean --onefile --windowed --name "DESCTRL Manager" ^
    --distpath . --workpath "%TEMPORARIO%" --specpath "%TEMPORARIO%" app.py
if errorlevel 1 (
    echo ERRO: compilacao falhou. O Manager esta aberto?
    pause
    exit /b 1
)
rmdir /s /q "%TEMPORARIO%" 2>nul
rmdir /s /q __pycache__ 2>nul
echo.
echo Pronto: "DESCTRL Manager.exe" atualizado nesta pasta.
pause
