@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem Use the project venv so packages never resolve against another interpreter.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [ERROR] .venv not found. Run setup.bat first.
    pause
    exit /b 1
)

rem OpenBLAS sizes its per-thread buffers by core count; on a 24-thread CPU
rem that aborts at "import numpy". app/__init__.py caps it as well - set here
rem too so child processes and debuggers start with the same limit.
if not defined OPENBLAS_NUM_THREADS set "OPENBLAS_NUM_THREADS=8"
if not defined OMP_NUM_THREADS set "OMP_NUM_THREADS=8"

rem 模型权重放在项目目录（E 盘），C 盘只留系统。TRANSE_MODELS_DIR 已在
rem registry.models_root() 里被识别；这里用 if not defined 保留用户自定义。
if not defined TRANSE_MODELS_DIR set "TRANSE_MODELS_DIR=%~dp0models"

echo Starting transE ...
"%PY%" -m app
if errorlevel 1 pause
endlocal