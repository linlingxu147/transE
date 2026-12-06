@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem 独立桥接：不开桌面界面，只给浏览器扩展供翻译。
rem 桌面版 transE 开着时不用跑这个（桌面内置同一桥接，端口被占本脚本会自动退出）。
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 找不到虚拟环境 .venv，请先运行 setup.bat
    pause
    exit /b 1
)

echo 启动 transE 浏览器桥接 ...
"%PY%" -m app.bridge
if errorlevel 1 pause
endlocal
