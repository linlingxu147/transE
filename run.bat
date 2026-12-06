@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem 优先用项目自带的虚拟环境，避免依赖装到别的解释器上
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 找不到虚拟环境 .venv
    echo 请先在本目录执行：
    echo     E:\anaconda\python.exe -m venv .venv
    echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

echo 启动 transE ...
"%PY%" -m app
if errorlevel 1 pause
endlocal
